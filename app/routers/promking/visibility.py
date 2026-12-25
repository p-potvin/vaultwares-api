"""Which videos the public sites list, for every count shown next to a term.

Same rule as ``build_video_filters(disabled="false")`` in videos.py: the video is
enabled and none of its performers, studios or categories is disabled.
``tests/test_promking_term_counts.py`` keeps the two in step.
"""
from __future__ import annotations

# Not correlated, so Postgres builds it once per query and hashes it.
_HIDDEN_VIDEO_IDS = (
    "SELECT vp.video_id FROM video_pornstars vp JOIN pornstars p ON p.id = vp.pornstar_id WHERE p.disabled = true"
    " UNION ALL "
    "SELECT vs.video_id FROM video_studios vs JOIN studios s ON s.id = vs.studio_id WHERE s.disabled = true"
    " UNION ALL "
    "SELECT vc.video_id FROM video_categories vc JOIN categories c ON c.id = vc.category_id WHERE c.disabled = true"
)


def countable_video_sql(alias: str, public: bool = True) -> str:
    """Condition on a ``videos`` row (named ``alias``) for it to count.

    ``public=False`` is for admin views that include disabled terms: every video
    of a disabled term is hidden, so the public rule would show them all as 0.
    """
    enabled = f"{alias}.disabled_at IS NULL"
    if not public:
        return enabled
    return f"{enabled} AND {alias}.id NOT IN ({_HIDDEN_VIDEO_IDS})"
