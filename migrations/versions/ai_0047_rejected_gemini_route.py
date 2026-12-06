"""Disable the obsolete VseLLM route only where a model 404 was observed.

Operators can explicitly reapprove it if the provider restores the model.
Provider credentials, policy and other candidates remain unchanged.
"""

import sqlalchemy as sa
from alembic import op

revision = "ai_0047"
down_revision = "business_0046"
branch_labels = depends_on = None


def upgrade():
    bind = op.get_bind()
    calls = sa.table(
        "ai_calls",
        sa.column("id", sa.Integer),
        sa.column("model", sa.String),
        sa.column("error_code", sa.String),
        sa.column("routing", sa.JSON),
    )
    model = "google/gemini-2.5-flash"
    latest = next(
        (
            row
            for row in bind.execute(
                sa.select(calls.c.error_code, calls.c.routing)
                .where(calls.c.model == model)
                .order_by(calls.c.id.desc())
                .limit(100)
            )
            if (row.routing or {}).get("selected_provider", "vsellm") == "vsellm"
        ),
        None,
    )
    if latest is None or latest.error_code != "provider_http_404":
        return
    control = sa.table(
        "ai_control",
        sa.column("id", sa.Integer),
        sa.column("revision", sa.Integer),
        sa.column("providers", sa.JSON),
        sa.column("policy", sa.JSON),
        sa.column("candidates", sa.JSON),
    )
    row = bind.execute(sa.select(control).where(control.c.id == 1)).first()
    candidates = list(row.candidates) if row else []
    found = False
    for index, candidate in enumerate(candidates):
        if candidate.get("provider", "vsellm") == "vsellm" and candidate["model"] == model:
            candidates[index] = {**candidate, "approved": False}
            found = True
    if not found:
        # A managed rejection must also override an environment candidate.
        candidates.append(
            {
                "provider": "vsellm",
                "model": model,
                "roles": ["critic_qa"],
                "approved": False,
                "input_rub_per_million": 33,
                "output_rub_per_million": 276,
                "max_input_tokens": 1048576,
                "max_output_tokens": 65536,
                "context_window": 1048576,
            }
        )
    if row:
        bind.execute(
            control.update()
            .where(control.c.id == 1)
            .values(candidates=candidates, revision=row.revision + 1)
        )
    else:
        bind.execute(
            control.insert().values(
                id=1, revision=1, providers=[], policy={}, candidates=candidates
            )
        )


def downgrade():
    # Do not silently reapprove a known rejected route on application rollback.
    pass
