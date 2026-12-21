"""Pydantic models for the promking router."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

Site = Literal["fxv", "pkt", "oneporn", "sexyprn"]
EmbedType = Literal["mp4", "hls"]
TaxonomyKind = Literal["pornstars", "studios", "categories"]
WriteTaxonomyKind = Literal["pornstars", "studios", "categories"]
GenderValue = Literal["male", "female", "unknown"]


class TermRef(BaseModel):
    id: int
    name: str
    slug: str
    description: Optional[str] = None
    image_url: Optional[str] = None
    gender: Optional[str] = None
    disabled: bool = False
    undesirable: bool = False
    video_count: Optional[int] = None
    # Names of terms merged into this one (tombstones whose merged_into_id points here).
    # Only filled by the by-slug lookup; empty elsewhere.
    aliases: list[str] = Field(default_factory=list)


class BatchVideoIdsRequest(BaseModel):
    video_ids: list[int] = Field(min_length=1)


class BatchChangeSourceRequest(BatchVideoIdsRequest):
    new_source: str = Field(min_length=1, max_length=80)


class BatchMetadataUpdateRequest(BatchVideoIdsRequest):
    updates: dict[str, object] = Field(min_length=1)


class BatchAddTaxonomyRequest(BatchVideoIdsRequest):
    kind: WriteTaxonomyKind
    term_ids: list[int] = Field(min_length=1)


class BatchRemoveTaxonomyRequest(BatchAddTaxonomyRequest):
    pass


class BatchCountResponse(BaseModel):
    count: int
    skipped: list[int] = Field(default_factory=list)


class BatchError(BaseModel):
    video_id: int
    reason: str


class BatchMetadataResponse(BaseModel):
    count: int
    errors: list[BatchError] = Field(default_factory=list)


class RemotePreviewItem(BaseModel):
    video_id: int
    media_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    # The site's own preview, for when the generated clip can't be served. When omitted, the
    # video's current preview_url is kept as the fallback (if it is an external URL).
    fallback_url: Optional[str] = Field(default=None, max_length=2048, pattern=r"^https?://")


class BatchRemotePreviewsRequest(BaseModel):
    items: list[RemotePreviewItem] = Field(min_length=1, max_length=1000)


class BatchRevertPreviewsRequest(BatchVideoIdsRequest):
    pass


class BatchVideoMergeRequest(BaseModel):
    primary_id: int
    merge_from: list[int] = Field(min_length=1)
    preserve_audio_preview: bool = True
    prefer_secondary_thumbnail: bool = False
    custom_title: Optional[str] = None
    custom_slug: Optional[str] = None


class BatchVideoMergeResponse(BaseModel):
    primary_id: int
    merged_ids: list[int]
    primary_slug: str
    views: int
    transferred_pornstars: int = 0
    transferred_studios: int = 0
    transferred_categories: int = 0
    preview_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    message: str


class DuplicateCandidateItem(BaseModel):
    id: int
    title: str
    slug: str
    source: Optional[str] = None
    views: int = 0
    duration_seconds: Optional[int] = None
    preview_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    qualities: Optional[Any] = None
    score: float = 0.0


class DuplicateClusterItem(BaseModel):
    title: str
    norm_title: str
    count: int
    primary: DuplicateCandidateItem
    secondaries: list[DuplicateCandidateItem]
    total_views: int


class DuplicateQueueResponse(BaseModel):
    total_clusters: int
    total_duplicate_videos: int
    redundant_count: int
    clusters: list[DuplicateClusterItem]


class BatchMergeQueueRequest(BaseModel):
    batch_size: int = Field(default=100, ge=1, le=1000)
    preserve_audio_preview: bool = True
    prefer_secondary_thumbnail: bool = False
    search: Optional[str] = None
    dry_run: bool = False


class BatchMergeQueueResponse(BaseModel):
    processed_clusters: int
    merged_secondaries_count: int
    remaining_clusters: int
    remaining_duplicate_videos: int
    message: str


class MergeAllDuplicatesRequest(BaseModel):
    batch_size: int = Field(default=250, ge=10, le=1000)
    max_clusters: int = Field(default=15000, ge=1, le=50000)
    preserve_audio_preview: bool = True
    prefer_secondary_thumbnail: bool = False
    dry_run: bool = False


class MergeAllDuplicatesResponse(BaseModel):
    total_processed_clusters: int
    total_merged_secondaries: int
    remaining_clusters: int
    duration_seconds: float
    message: str


class TaxonomyRename(BaseModel):
    term_id: int
    new_name: str = Field(min_length=1, max_length=160)
    new_slug: Optional[str] = Field(default=None, min_length=1, max_length=160)


class BatchTaxonomyRenameRequest(BaseModel):
    renames: list[TaxonomyRename] = Field(min_length=1)


class TaxonomySlugUpdate(BaseModel):
    term_id: int
    new_slug: str = Field(min_length=1, max_length=180)


class BatchTaxonomySlugUpdateRequest(BaseModel):
    updates: list[TaxonomySlugUpdate] = Field(min_length=1)


class TaxonomyConflict(BaseModel):
    term_id: int
    reason: str


class UpdatedTaxonomyTerm(BaseModel):
    term_id: int
    name: str
    slug: str


class BatchTaxonomyUpdateResponse(BaseModel):
    count: int
    conflicts: list[TaxonomyConflict] = Field(default_factory=list)
    errors: list[TaxonomyConflict] = Field(default_factory=list)
    updated: list[UpdatedTaxonomyTerm] = Field(default_factory=list)


class BatchTaxonomyMergeRequest(BaseModel):
    primary_id: int
    merge_from: list[int] = Field(min_length=1)


class BatchTaxonomyMergeResponse(BaseModel):
    merged_count: int
    video_recount: int


class BatchTaxonomyDeleteRequest(BaseModel):
    term_ids: list[int] = Field(min_length=1)


class BatchTaxonomyDeleteResponse(BaseModel):
    deleted_count: int
    videos_orphaned: int


class BatchTaxonomyDisableRequest(BaseModel):
    term_ids: list[int] = Field(min_length=1)


class BatchTaxonomyUndesirableRequest(BaseModel):
    term_ids: list[int] = Field(min_length=1)
    undesirable: bool = True


class BatchTaxonomyDisableResponse(BaseModel):
    count: int


class TaxonomyGenderUpdate(BaseModel):
    pornstar_id: int
    gender: Optional[GenderValue] = None


class BatchTaxonomyGenderUpdateRequest(BaseModel):
    updates: list[TaxonomyGenderUpdate] = Field(min_length=1)


class BatchTaxonomyGenderUpdateResponse(BaseModel):
    count: int
    errors: list[TaxonomyConflict] = Field(default_factory=list)


class OnlyfansMediaOut(BaseModel):
    thumbnail_url: Optional[str] = None
    preview_video_url: Optional[str] = None
    sprite_url: Optional[str] = None
    sprite_vtt_url: Optional[str] = None
    tile_width: int = 160
    tile_height: int = 90
    tile_count: int = 30
    tiles_per_row: int = 6
    interval_seconds: float = 0.0


class VideoListItem(BaseModel):
    id: int
    site: Optional[Site] = None
    source: Optional[str] = None
    title: str
    slug: str
    thumbnail_url: Optional[str] = None
    preview_url: Optional[str] = None
    duration_seconds: Optional[int] = None
    views: int = 0
    likes: int = 0
    dislikes: int = 0
    uploaded_at: Optional[datetime] = None
    created_at: datetime
    disabled_at: Optional[datetime] = None
    is_disabled: bool = False
    pornstars: list[TermRef] = Field(default_factory=list)
    studios: list[TermRef] = Field(default_factory=list)
    qualities: Optional[list[dict]] = None
    is_onlyfans: bool = False
    onlyfans_media: Optional[OnlyfansMediaOut] = None
    sprite_url: Optional[str] = None


class PredictedTermRef(TermRef):
    """A category the vision tagger predicted for a video (not a human tag); ``score`` is the probe's probability."""
    score: float


class VideoDetail(VideoListItem):
    source: str
    source_url: str
    embed_url: str
    embed_type: EmbedType
    description: Optional[str] = None
    categories: list[TermRef] = Field(default_factory=list)
    # Never mixed into ``categories``: those are the human tags. Empty until the vision lab writes predictions.
    predicted_categories: list[PredictedTermRef] = Field(default_factory=list)
    updated_at: datetime


TermType = Literal["pornstar", "studio", "category"]


class FetchRunRequest(BaseModel):
    site: Site
    source: str
    pages: int = Field(ge=1, le=100, default=3)
    start_page: int = Field(ge=1, default=1)
    # Term-scoped fetch (studio / pornstar / category archive). When term_type
    # is set the run ignores the manual cursor and walks the archive from
    # page 1 sequentially. fetch_all keeps paging until an empty page.
    term_type: Optional[TermType] = None
    term_name: Optional[str] = None
    term_slug: Optional[str] = None
    fetch_all: bool = False


class FetchRunHandle(BaseModel):
    run_id: str
    site: Site
    source: str
    pages: int
    started_at: datetime


class FetchRunSummary(BaseModel):
    id: int
    site: Site
    source: str
    started_at: datetime
    finished_at: Optional[datetime]
    fetched: int
    added: int
    skipped: int
    errors: int
    query: Optional[str] = None


class SettingsPayload(BaseModel):
    """Per-site settings — free-form JSON-able dict."""
    values: dict


class TopVideoRef(BaseModel):
    id: int
    slug: str
    title: str
    views: int
    duration_seconds: Optional[int] = None
    thumbnail_url: Optional[str] = None


class TopTermRef(BaseModel):
    id: int
    name: str
    slug: str
    video_count: int
    view_sum: int


class ViewsSummary(BaseModel):
    total: int
    avg_per_video: float
    max_single: int
    videos_with_views: int  # count of videos where views > 0


class CatalogHealth(BaseModel):
    total: int
    disabled: int
    missing_thumbnail: int
    missing_duration: int
    missing_description: int
    failed_preview: int = 0


class FetchActivity(BaseModel):
    """Last-N-day fetcher aggregate. N is 7 by default; the client displays it."""
    window_days: int
    runs: int
    fetched: int
    added: int
    skipped: int
    errors: int


class CatalogGrowth(BaseModel):
    added_24h: int
    added_7d: int
    added_30d: int


class TpdbEnrichment(BaseModel):
    enriched_count: int
    enrichment_pct: float


class DiscoveryHealthStats(BaseModel):
    no_categories: int
    no_pornstars: int
    no_studios: int


class SearchQuerySummary(BaseModel):
    query: str
    n: int


class DeadEndSearchSummary(BaseModel):
    query: str
    n: int


class ConversionSummary(BaseModel):
    total_conversions: int
    total_payout: float


class StatsResponse(BaseModel):
    videos_total: dict[str, int] = Field(default_factory=dict)  # site -> count
    videos_per_source: list[dict] = Field(default_factory=list)
    fetch_runs_recent: list[FetchRunSummary] = Field(default_factory=list)
    # New in v0.2.24 — richer per-site breakdown for the Stats tab.
    views: Optional[ViewsSummary] = None
    catalog_health: Optional[CatalogHealth] = None
    fetch_activity_7d: Optional[FetchActivity] = None
    top_videos: list[TopVideoRef] = Field(default_factory=list)
    top_studios: list[TopTermRef] = Field(default_factory=list)
    top_pornstars: list[TopTermRef] = Field(default_factory=list)
    top_categories: list[TopTermRef] = Field(default_factory=list)
    favourites_total: int = 0
    # Added in v0.3.0
    catalog_growth: Optional[CatalogGrowth] = None
    tpdb_enrichment: Optional[TpdbEnrichment] = None
    discovery_health: Optional[DiscoveryHealthStats] = None
    fetch_error_rate_7d: float = 0.0
    top_searches: list[SearchQuerySummary] = Field(default_factory=list)
    top_dead_end_searches: list[DeadEndSearchSummary] = Field(default_factory=list)
    conversions: Optional[ConversionSummary] = None


class SearchLogRequest(BaseModel):
    site: Site
    query: str
    results_count: int


class SearchClickRequest(BaseModel):
    """A click on a search result: the (query, video, rank) signal search tuning needs."""
    site: Site
    query: str = Field(min_length=1, max_length=200)
    video_slug: str = Field(min_length=1, max_length=300)
    rank: int = Field(ge=1, le=1000)
    mode: Literal["keyword", "hybrid", "semantic"] = "keyword"


class AdClickRequest(BaseModel):
    site: Site
    ad_id: str
    placement: Optional[str] = None


class VideoReactionRequest(BaseModel):
    anon_id: Optional[str] = None
    user_id: Optional[int] = None
    reaction_type: str  # 'like' or 'dislike'


class VideoPlayRequest(BaseModel):
    site: Site
    anon_id: Optional[str] = None
    user_id: Optional[int] = None
    duration_watched: Optional[int] = None
    completed: int = 0  # 0 or 1


class PostbackRequest(BaseModel):
    site: Site
    offer_id: Optional[str] = None
    offer_name: Optional[str] = None
    aff_click_id: Optional[str] = None
    transaction_id: Optional[str] = None
    payout: Optional[str] = None
    currency: Optional[str] = None
    source: Optional[str] = None
    ip: Optional[str] = None
    ran: Optional[str] = None
    raw_params: dict


class QueryRequest(BaseModel):
    sql: str


class FuzzyReplaceCandidateTerm(BaseModel):
    id: int
    name: str
    slug: str
    gender: Optional[str] = None
    image_url: Optional[str] = None
    video_count: int = 0
    disabled: bool = False
    undesirable: bool = False


class FuzzyReplaceItem(BaseModel):
    source: FuzzyReplaceCandidateTerm
    target: FuzzyReplaceCandidateTerm
    tier: str
    reason: str
    similarity: float = 1.0
    gender_compatible: bool = True


class FuzzyReplaceQueueResponse(BaseModel):
    total: int
    counts_by_tier: dict[str, int] = Field(default_factory=dict)
    items: list[FuzzyReplaceItem] = Field(default_factory=list)


class BatchTaxonomyReplacePair(BaseModel):
    source_id: int
    target_id: Optional[int] = None
    target_ids: list[int] = Field(default_factory=list)


class BatchTaxonomyReplaceRequest(BaseModel):
    pairs: list[BatchTaxonomyReplacePair] = Field(min_length=1)


class BatchTaxonomyReplaceResponse(BaseModel):
    replaced_count: int
    video_recount: int
    errors: list[TaxonomyConflict] = Field(default_factory=list)


class SitemapVideoItem(BaseModel):
    id: int
    slug: str
    title: str
    description: Optional[str] = None
    duration_seconds: Optional[int] = None
    created_at: datetime
    updated_at: Optional[datetime] = None
    uploaded_at: Optional[datetime] = None
    views: int = 0
    has_thumbnail: bool = True


class SitemapSummaryResponse(BaseModel):
    site: Site
    total: int
    pages: int
    limit: int
    lastmod: Optional[datetime] = None


class SitemapVideosPageResponse(BaseModel):
    site: Site
    page: int
    limit: int
    total: int
    pages: int
    items: list[SitemapVideoItem]




# ── Predicted categories (vision lab write-back, shared-tube docs/video-understanding-plan.md §6 step 2) ──

class PredictedTag(BaseModel):
    # A label from the lab's visual vocabulary; matched to an existing category by name or slug.
    label: str = Field(min_length=1, max_length=80)
    score: float = Field(ge=0.0, le=1.0)


class PredictedTagsItem(BaseModel):
    video_id: int
    tags: list[PredictedTag] = Field(default_factory=list, max_length=40)


class BatchPredictedTagsRequest(BaseModel):
    # The probe set that made the predictions, e.g. "embeddinggemma-2:picture#v388".
    model: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.:#@/+-]+$")
    items: list[PredictedTagsItem] = Field(min_length=1, max_length=1000)
    # True: a video's earlier predictions from this model that are not in the new list are removed.
    replace: bool = True


class BatchPredictedTagsResponse(BaseModel):
    videos: int
    written: int
    removed: int = 0
    skipped_human: int = 0
    unmatched_labels: dict[str, int] = Field(default_factory=dict)
    errors: list[BatchError] = Field(default_factory=list)


class RevertPredictedTagsRequest(BaseModel):
    model: str = Field(min_length=1, max_length=80, pattern=r"^[A-Za-z0-9_.:#@/+-]+$")
    video_ids: Optional[list[int]] = None
