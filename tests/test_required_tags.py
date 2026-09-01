"""Tests for exact AND matching of digest required source tags."""

from datetime import date
from pathlib import Path
from typing import Literal

import httpx
import pytest

import rootcoz_slack_digest.service as service
from rootcoz_slack_digest.models import (
    AppConfig,
    DigestConfig,
    JobRow,
    RootcozConfig,
    Target,
    WeekWindow,
    load_config,
)
from rootcoz_slack_digest.rootcoz_client import (
    RootcozClient,
    RootcozDataSourceConfigurationError,
)
from rootcoz_slack_digest.service import run_digest
from rootcoz_slack_digest.week import week_from_dates

FetchMethod = Literal["fetch_job_rows", "fetch_all_jobs"]
FETCH_METHODS: tuple[FetchMethod, ...] = ("fetch_job_rows", "fetch_all_jobs")
REQUIRED_TAGS = ["source-a", "source-b"]
WINDOW = week_from_dates(date(2026, 7, 26), date(2026, 8, 1))
TARGET = Target.model_validate({"team": "network", "slack": {"channel": "C1"}})


def _api_job(job_id: str, tags: object) -> dict[str, object]:
    return {
        "job_id": job_id,
        "job_name": job_id,
        "metadata": {"team": "network", "version": "4.22", "labels": ["gating"]},
        "failure_count": 1,
        "reviewed_count": 0,
        "tags": tags,
    }


def _fetch_rows(
    method_name: FetchMethod,
    jobs: list[dict[str, object]],
    required_tags: list[str],
    *,
    include_tags: list[str] | None = None,
) -> list[JobRow]:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json=jobs)

    http = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url="https://rootcoz.example",
    )
    cfg = RootcozConfig(url="https://rootcoz.example", api_key="test-key")
    try:
        with RootcozClient(cfg, client=http) as client:
            if method_name == "fetch_job_rows":
                return client.fetch_job_rows(
                    WINDOW,
                    team="network",
                    include_tags=include_tags,
                    required_tags=required_tags,
                )
            return client.fetch_all_jobs(
                WINDOW,
                team="network",
                include_tags=include_tags,
                required_tags=required_tags,
            )
    finally:
        http.close()


@pytest.mark.parametrize("method_name", FETCH_METHODS)
def test_required_tags_accept_job_with_both_exact_tags(method_name: FetchMethod) -> None:
    rows = _fetch_rows(
        method_name,
        [_api_job("both", ["source-a", "source-b"])],
        REQUIRED_TAGS,
    )

    assert [row.job_id for row in rows] == ["both"]


def test_required_tags_accept_superset_with_extra_tags() -> None:
    rows = _fetch_rows(
        "fetch_job_rows",
        [_api_job("superset", ["extra-before", *REQUIRED_TAGS, "extra-after"])],
        REQUIRED_TAGS,
    )

    assert [row.job_id for row in rows] == ["superset"]


@pytest.mark.parametrize("missing_tag", REQUIRED_TAGS)
def test_required_tags_reject_job_missing_either_required_tag(missing_tag: str) -> None:
    tags = [tag for tag in REQUIRED_TAGS if tag != missing_tag]

    rows = _fetch_rows("fetch_job_rows", [_api_job("missing", tags)], REQUIRED_TAGS)

    assert rows == []


def test_required_tags_reject_substring_only_matches() -> None:
    rows = _fetch_rows(
        "fetch_job_rows",
        [_api_job("substring-only", ["source-a-extra", "source-b-extra"])],
        REQUIRED_TAGS,
    )

    assert rows == []


@pytest.mark.parametrize(
    "malformed_tags",
    [
        {"source-a": True, "source-b": True},
        42,
        ["source-a", "source-b", 42],
    ],
    ids=["dict", "non-list", "non-string-element"],
)
def test_required_tags_reject_malformed_tag_values(malformed_tags: object) -> None:
    rows = _fetch_rows(
        "fetch_job_rows",
        [_api_job("malformed", malformed_tags)],
        REQUIRED_TAGS,
    )

    assert rows == []


def test_malformed_tag_value_does_not_drop_job_without_tag_filters() -> None:
    rows = _fetch_rows(
        "fetch_job_rows",
        [_api_job("malformed", 42)],
        [],
    )

    assert [row.job_id for row in rows] == ["malformed"]


def test_include_tags_and_required_tags_both_must_match() -> None:
    jobs = [
        _api_job("both-filters", [*REQUIRED_TAGS, "release-trigger"]),
        _api_job("required-only", REQUIRED_TAGS),
        _api_job("include-only", ["release-trigger", "source-a"]),
    ]

    rows = _fetch_rows(
        "fetch_job_rows",
        jobs,
        REQUIRED_TAGS,
        include_tags=["release"],
    )

    assert [row.job_id for row in rows] == ["both-filters"]


@pytest.mark.parametrize("method_name", FETCH_METHODS)
def test_empty_required_tags_preserves_all_jobs(method_name: FetchMethod) -> None:
    jobs = [
        _api_job("both", ["source-a", "source-b"]),
        _api_job("missing-one", ["source-a"]),
        _api_job("substring-only", ["source-a-extra", "source-b-extra"]),
    ]

    rows = _fetch_rows(method_name, jobs, [])

    assert [row.job_id for row in rows] == ["both", "missing-one", "substring-only"]


def test_digest_required_tags_defaults_to_empty() -> None:
    assert AppConfig().digest.required_tags == []


def test_digest_required_tags_loads_from_toml(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text('[digest]\nrequired_tags = ["source-a", "source-b"]\n', encoding="utf-8")

    cfg = load_config(path)

    assert cfg.digest.required_tags == REQUIRED_TAGS


class _LegacyRootcozDataSource:
    """Injected data source implementing the pre-required_tags fetch signatures."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def fetch_job_rows(
        self,
        window: WeekWindow,
        *,
        team: str = "",
        labels: list[str] | None = None,
        exclude_labels: list[str] | None = None,
        exclude_versions: list[str] | None = None,
        include_tags: list[str] | None = None,
    ) -> list[JobRow]:
        del window, labels, exclude_labels, exclude_versions, include_tags
        self.calls.append(("fetch_job_rows", team))
        if team != "normal":
            return []
        return [JobRow(job_id="normal", job_name="normal", team=team, failure_count=1)]

    def fetch_all_jobs(
        self,
        window: WeekWindow,
        *,
        team: str = "",
        labels: list[str] | None = None,
        exclude_labels: list[str] | None = None,
        exclude_versions: list[str] | None = None,
        include_tags: list[str] | None = None,
    ) -> list[JobRow]:
        del window, labels, exclude_labels, exclude_versions, include_tags
        self.calls.append(("fetch_all_jobs", team))
        return [JobRow(job_id="celebration", job_name="celebration", team=team)]

    def close(self) -> None:
        """No-op for data-source compatibility."""


def test_required_tags_reject_legacy_data_source_before_fetch() -> None:
    client = _LegacyRootcozDataSource()

    with pytest.raises(
        RootcozDataSourceConfigurationError,
        match="required_tags.*data source.*does not support required tag filtering",
    ):
        run_digest(
            AppConfig(digest=DigestConfig(required_tags=REQUIRED_TAGS)),
            dry_run=True,
            date_from=date(2026, 7, 27),
            date_to=date(2026, 8, 2),
            targets=[TARGET],
            rootcoz_client=client,
        )

    assert client.calls == []


def test_required_tags_reject_subclass_inheriting_capability_before_fetch() -> None:
    calls: list[str] = []

    def legacy_init(self: RootcozClient) -> None:
        pass

    def legacy_fetch_job_rows(
        self: RootcozClient,
        window: WeekWindow,
        *,
        team: str = "",
        labels: list[str] | None = None,
        exclude_labels: list[str] | None = None,
        exclude_versions: list[str] | None = None,
        include_tags: list[str] | None = None,
    ) -> list[JobRow]:
        del self, window, team, labels, exclude_labels, exclude_versions, include_tags
        calls.append("fetch_job_rows")
        return []

    def legacy_fetch_all_jobs(
        self: RootcozClient,
        window: WeekWindow,
        *,
        team: str = "",
        labels: list[str] | None = None,
        exclude_labels: list[str] | None = None,
        exclude_versions: list[str] | None = None,
        include_tags: list[str] | None = None,
    ) -> list[JobRow]:
        del self, window, team, labels, exclude_labels, exclude_versions, include_tags
        calls.append("fetch_all_jobs")
        return []

    legacy_client_type = type(
        "LegacySignatureRootcozClient",
        (RootcozClient,),
        {
            "__init__": legacy_init,
            "fetch_job_rows": legacy_fetch_job_rows,
            "fetch_all_jobs": legacy_fetch_all_jobs,
        },
    )
    client = legacy_client_type()
    assert "supports_required_tags" not in vars(type(client))

    with pytest.raises(RootcozDataSourceConfigurationError):
        run_digest(
            AppConfig(digest=DigestConfig(required_tags=REQUIRED_TAGS)),
            dry_run=True,
            date_from=date(2026, 7, 27),
            date_to=date(2026, 8, 2),
            targets=[TARGET],
            rootcoz_client=client,
        )

    assert calls == []


def test_required_tags_reject_injected_rows_before_rendering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    render_calls: list[str] = []

    def record_render(**kwargs: object) -> str:
        del kwargs
        render_calls.append("build_message")
        return "must not render"

    monkeypatch.setattr(service, "build_message", record_render)

    with pytest.raises(
        RootcozDataSourceConfigurationError,
        match="required_tags.*injected rows.*raw tags.*cannot be verified",
    ):
        run_digest(
            AppConfig(digest=DigestConfig(required_tags=REQUIRED_TAGS)),
            dry_run=True,
            date_from=date(2026, 7, 27),
            date_to=date(2026, 8, 2),
            rows=[
                JobRow(
                    job_id="offline",
                    job_name="offline",
                    team="network",
                    failure_count=1,
                )
            ],
            targets=[TARGET],
        )

    assert render_calls == []


def test_empty_required_tags_preserves_injected_rows_rendering() -> None:
    result = run_digest(
        AppConfig(digest=DigestConfig(required_tags=[])),
        dry_run=True,
        date_from=date(2026, 7, 27),
        date_to=date(2026, 8, 2),
        rows=[
            JobRow(
                job_id="offline",
                job_name="offline",
                team="network",
                failure_count=1,
            )
        ],
        targets=[TARGET],
    )

    assert [row.job_id for row in result.rows] == ["offline"]
    assert "offline" in str(result.payload)


def test_empty_required_tags_support_legacy_fetch_signatures() -> None:
    client = _LegacyRootcozDataSource()

    result = run_digest(
        AppConfig(),
        dry_run=True,
        date_from=date(2026, 7, 27),
        date_to=date(2026, 8, 2),
        targets=[
            Target.model_validate({"team": "normal", "slack": {"channel": "C1"}}),
            Target.model_validate({"team": "celebration", "slack": {"channel": "C2"}}),
        ],
        rootcoz_client=client,
    )

    assert client.calls == [
        ("fetch_job_rows", "normal"),
        ("fetch_job_rows", "celebration"),
        ("fetch_all_jobs", "celebration"),
    ]
    assert [row.job_id for row in result.rows] == ["normal"]
    assert [row.job_id for row in result.target_results[1].celebration_jobs] == ["celebration"]


def test_normal_fetch_applies_configured_required_tags() -> None:
    jobs = [
        _api_job("both", ["source-a", "source-b"]),
        _api_job("missing-one", ["source-a"]),
        _api_job("substring-only", ["source-a-extra", "source-b-extra"]),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, json=jobs)

    http = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url="https://rootcoz.example",
    )
    cfg = AppConfig(
        digest=DigestConfig(required_tags=REQUIRED_TAGS),
        rootcoz=RootcozConfig(url="https://rootcoz.example", api_key="test-key"),
    )
    try:
        with RootcozClient(cfg.rootcoz, client=http) as client:
            result = run_digest(
                cfg,
                dry_run=True,
                date_from=date(2026, 7, 27),
                date_to=date(2026, 8, 2),
                targets=[TARGET],
                rootcoz_client=client,
            )
    finally:
        http.close()

    assert [row.job_id for row in result.rows] == ["both"]


def test_celebration_all_jobs_applies_configured_required_tags() -> None:
    jobs = [
        _api_job("both", ["source-a", "source-b"]),
        _api_job("missing-one", ["source-a"]),
        _api_job("substring-only", ["source-a-extra", "source-b-extra"]),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("review_status") == "not_reviewed":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=jobs)

    http = httpx.Client(
        transport=httpx.MockTransport(handler),
        base_url="https://rootcoz.example",
    )
    cfg = AppConfig(
        digest=DigestConfig(required_tags=REQUIRED_TAGS),
        rootcoz=RootcozConfig(url="https://rootcoz.example", api_key="test-key"),
    )
    try:
        with RootcozClient(cfg.rootcoz, client=http) as client:
            result = run_digest(
                cfg,
                dry_run=True,
                date_from=date(2026, 7, 27),
                date_to=date(2026, 8, 2),
                targets=[TARGET],
                rootcoz_client=client,
            )
    finally:
        http.close()

    target_result = result.target_results[0]
    assert target_result.rows == []
    assert [row.job_id for row in target_result.celebration_jobs] == ["both"]
    assert target_result.total_jobs == 1
