import pytest
from app.routers.promking.taxonomy.dictionaries import (
    clean_title_for_search,
    extract_categories_from_title,
    KNOWN_STUDIOS,
    CATEGORY_STEMS,
)
from app.routers.promking.tpdb import generate_candidate_scene_queries
from app.routers.promking.taxonomy.classifier import TaxonomyClassifier


def test_clean_title_for_search():
    assert clean_title_for_search("Brazzers - Nicole Aniston & Johnny Sins - Shower Power 1080p") == "Brazzers Nicole Aniston & Johnny Sins Shower Power"
    assert clean_title_for_search("Blacked - Gianna Dior - First Interracial 4k.mp4") == "Blacked Gianna Dior First Interracial"
    assert clean_title_for_search("pxp.cool - Tushy - Angela White - Anal Addiction [FullHD]") == "Tushy Angela White Anal Addiction"


def test_candidate_scene_queries():
    c = generate_candidate_scene_queries(
        "Brazzers - Nicole Aniston - Shower Power 1080p",
        studio_hint="Brazzers",
        performer_hints=["Nicole Aniston"]
    )
    # Must include full title, the pure scene title "Shower Power"
    assert any("Shower Power" in cand for cand in c)


def test_extract_categories_from_title():
    cats1 = extract_categories_from_title("Cock Sucking Epiphany: Brunette Slobbers Over Massive Hard-On")
    assert "Blowjob" in cats1
    assert "Brunette" in cats1

    cats2 = extract_categories_from_title("Sexy Toes Clinic: Horny Nurse Loves Giving Footjobs")
    assert "Footjob" in cats2 or "Foot Fetish" in cats2
    assert "Roleplay" in cats2

    cats3 = extract_categories_from_title("Big Wet Milf Asses! Anal!")
    assert "Anal" in cats3
    assert "MILF" in cats3


def test_taxonomy_classifier_isolation():
    clf = TaxonomyClassifier(
        db_studios={"Brazzers", "Vixen", "Blacked"},
        db_pornstars={"Angela White", "Blake Blossom"}
    )
    # Even if "Anal" or "MILF" was mistakenly supplied as a studio or model, it MUST NOT become a studio/pornstar
    cats, stars, studs = clf.classify_video_tags(
        title="Blake Blossom In Hardcore Anal",
        categories=["Anal", "MILF"],
        pornstars=["Anal", "Blake Blossom"],
        studios=["Anal", "Brazzers"]
    )
    assert "Brazzers" in studs
    assert "Blake Blossom" in stars
    assert "Anal" not in studs
    assert "Anal" not in stars
    assert "Anal" in cats
    assert "MILF" in cats


def test_classifier_does_not_promote_single_word_category_tags_or_split_fragments():
    clf = TaxonomyClassifier(
        db_studios=set(),
        db_pornstars={"Beauty", "Rose", "Ella", "Alexandra", "Ella Alexandra", "Rachel", "Rivers", "rockelle"},
    )
    # Single-word category tags (/tags/beauty, /tags/rose, /tags/ella, /tags/alexandra)
    # must stay categories rather than turning into performers.
    cats, stars, _ = clf.classify_video_tags(
        title="Ella Alexandra starting in the kitchen",
        categories=["OnlyFans", "beauty", "rose", "ella", "alexandra"],
        pornstars=["Ella Alexandra", "Ella"],
        studios=[],
    )
    assert stars == ["Ella Alexandra"]
    assert "Beauty" not in stars and "beauty" not in stars
    assert "Rose" not in stars and "rose" not in stars
    assert "Ella" not in stars
    assert "Alexandra" not in stars
    assert "Beauty" in [c.title() for c in cats] or "beauty" in [c.lower() for c in cats]

    # Single-word noise/fragment pornstar hints are rejected
    cats2, stars2, _ = clf.classify_video_tags(
        title="Some Scene",
        categories=["rivers"],
        pornstars=["rockelle", "rivers", "doll", "bazooka", "the", "she"],
        studios=[],
    )
    assert stars2 == []


def _import_classifier(**kwargs):
    return TaxonomyClassifier(
        db_studios={"Example Studio"},
        db_pornstars={"Jane Doe", "Amber", "janedoeofficial", "holidays"},
        db_categories={"Kitchen", "Holidays"},
        shared_name_words={"amber"},
        **kwargs,
    )


def test_source_tags_never_create_a_category():
    cats, stars, _ = _import_classifier().classify_video_tags(
        title="Jane Doe 15 waiting in the kitchen",
        categories=["Solo", "Big Tits", "Kitchen", "15", "Waiting", "I Have", "Unknown Person", "Amber"],
        pornstars=[],
        studios=[],
        allow_new_categories=False,
    )
    # known ones stay; numbers, title words, unknown names and an ambiguous first name do not
    assert cats == ["Solo", "Big Tits", "Kitchen"]
    assert stars == []


def test_performer_tags_go_to_the_performers():
    cats, stars, _ = _import_classifier().classify_video_tags(
        title="Waiting for you",
        categories=["Solo", "Jane Doe", "JaneDoeOfficial", "Holidays"],
        pornstars=[],
        studios=[],
        allow_new_categories=False,
    )
    # a real category wins over a performer with the same name
    assert cats == ["Solo", "Holidays"]
    assert [s.lower() for s in stars] == ["jane doe", "janedoeofficial"]


def test_single_word_tag_is_only_a_performer_when_it_is_one_handle():
    clf = _import_classifier()
    assert clf.is_performer_handle("janedoeofficial")
    assert not clf.is_performer_handle("amber", title="amber at home")
    # the caller did not look up shared names: never promote
    assert not TaxonomyClassifier(db_pornstars={"janedoeofficial"}).is_performer_handle("janedoeofficial")


def test_new_categories_stay_possible_for_the_scene_catalog():
    cats, _, _ = _import_classifier().classify_video_tags(
        title="", categories=["Balcony View"], pornstars=[], studios=[]
    )
    assert cats == ["Balcony View"]
