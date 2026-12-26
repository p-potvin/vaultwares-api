"""Which videos the public sites list, for every count shown next to a term.

Same rule as ``build_video_filters(disabled="false")`` in videos.py: the video is
enabled and none of its performers, studios or categories is disabled.
``tests/test_promking_term_counts.py`` keeps the two in step.
"""
from __future__ import annotations

# (link table, term table, join, link alias, term alias) for the three kinds of term.
_LINKS = (
    ("video_pornstars vp", "pornstars p", "p.id = vp.pornstar_id", "vp", "p"),
    ("video_studios vs", "studios s", "s.id = vs.studio_id", "vs", "s"),
    ("video_categories vc", "categories c", "c.id = vc.category_id", "vc", "c"),
)

# Not correlated: Postgres builds the set of hidden videos and hashes it. Inside a
# per-term subquery it builds that set again for every term.
_HIDDEN_VIDEO_IDS = " UNION ALL ".join(
    f"SELECT {lk}.video_id FROM {link} JOIN {term} ON {on} WHERE {t}.disabled = true"
    for link, term, on, lk, t in _LINKS
)


def countable_video_sql(alias: str, public: bool = True, *, whole_catalog: bool = False) -> str:
    """Condition on a ``videos`` row (named ``alias``) for it to count.

    ``public=False`` is for admin views that include disabled terms: every video
    of a disabled term is hidden, so the public rule would show them all as 0.

    By default each video is looked up on its own, which suits a search or one
    page of terms. ``whole_catalog=True`` builds the set of hidden videos once,
    which is faster when one query counts every term.
    """
    enabled = f"{alias}.disabled_at IS NULL"
    if not public:
        return enabled
    if whole_catalog:
        return f"{enabled} AND {alias}.id NOT IN ({_HIDDEN_VIDEO_IDS})"
    return enabled + "".join(
        f" AND NOT EXISTS (SELECT 1 FROM {link} JOIN {term} ON {on} WHERE {t}.disabled = true AND {lk}.video_id = {alias}.id)"
        for link, term, on, lk, t in _LINKS
    )
