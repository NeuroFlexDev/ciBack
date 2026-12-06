import importlib

import pytest
import sqlalchemy as sa

from app.ai import control, routing
from app.core.config import AIRoutingCandidate, settings


@pytest.mark.parametrize(
    "error,provider,disabled",
    [
        ("provider_http_404", "vsellm", True),
        (None, "vsellm", False),
        ("provider_timeout", "vsellm", False),
        ("provider_http_404", "another", False),
    ],
)
@pytest.mark.parametrize("managed", [False, True])
def test_retirement_preserves_configuration_and_overrides_environment(
    monkeypatch, error, provider, disabled, managed
):
    migration = importlib.import_module("migrations.versions.ai_0047_rejected_gemini_route")
    engine = sa.create_engine("sqlite://")
    metadata = sa.MetaData()
    calls = sa.Table(
        "ai_calls",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("model", sa.String),
        sa.Column("routing", sa.JSON),
        sa.Column("error_code", sa.String),
    )
    config = sa.Table(
        "ai_control",
        metadata,
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("revision", sa.Integer),
        sa.Column("providers", sa.JSON),
        sa.Column("policy", sa.JSON),
        sa.Column("candidates", sa.JSON),
    )
    metadata.create_all(engine)
    candidate = AIRoutingCandidate(
        provider="vsellm",
        model="google/gemini-2.5-flash",
        roles=["critic_qa"],
        approved=True,
        independent_review=True,
        input_rub_per_million=33,
        output_rub_per_million=276,
        max_input_tokens=1048576,
        max_output_tokens=65536,
        context_window=1048576,
    )
    other = candidate.model_copy(update={"model": "anthropic/claude-sonnet-4.6"})
    providers = [{"sealed_key": "unchanged-encrypted-value"}]
    with engine.begin() as connection:
        connection.execute(
            config.insert().values(
                id=1,
                revision=7,
                providers=providers,
                policy={"mode": "adaptive"},
                candidates=[other.model_dump(mode="json")]
                + ([candidate.model_dump(mode="json")] if managed else []),
            )
        )
        connection.execute(
            calls.insert().values(
                id=1,
                model=candidate.model,
                routing={"selected_provider": provider},
                error_code=error,
            )
        )
        monkeypatch.setattr(migration.op, "get_bind", lambda: connection)
        migration.upgrade()
        row = dict(connection.execute(sa.select(config)).first()._mapping)
        assert row["providers"] == providers and row["policy"] == {"mode": "adaptive"}
        assert row["candidates"][0] == other.model_dump(mode="json")
        assert row["revision"] == (8 if disabled else 7)
        monkeypatch.setattr(control, "read_snapshot", lambda: row)
        monkeypatch.setattr(settings, "AI_ROUTING_CANDIDATES", [candidate])
        control.invalidate()
        merged = next(item for item in control.candidates() if item.model == candidate.model)
        assert merged.approved is not disabled
        assert (
            candidate.model in [item.model for item in routing.enabled_candidates("critic_qa")]
        ) is not disabled
