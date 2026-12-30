import pytest

from qbclean.bonus import _is_official_for_site
from qbclean.engine import analyze, make_plan, official_sites, selection_keeps_resource
from qbclean.models import Policy, Selection, SiteRule
from test_engine import A, B, fixture_snapshot


def test_task_official_sites_intersect_release_origin_and_current_sites():
    task = {"sites": ["pit:one", "pit:two"], "release": {"sites": ["pit:two"]}}
    assert official_sites(task) == ["pit:two"]


def test_selection_keeps_resource_per_downloader_and_official_only():
    tasks = {
        "a": {"client_id": "qb-2", "sites": ["ka"], "release": {"sites": ["ka"]}},
        "b": {"client_id": "qb-2", "sites": ["kb"], "release": {"sites": ["other"]}},
        "c": {"client_id": "qb", "sites": ["kc"], "release": {"sites": ["kc"]}},
    }
    selection = Selection(keep_sites=["ka", "kb", "kc"], keep_sites_by_client={"qb-2": ["ka"], "qb": []})
    assert selection_keeps_resource(["a"], tasks, selection) is True
    assert selection_keeps_resource(["b"], tasks, selection) is False
    assert selection_keeps_resource(["c"], tasks, selection) is False
    official = selection.model_copy(update={"keep_official_only": True})
    assert selection_keeps_resource(["a"], tasks, official) is True
    assert selection_keeps_resource(["b"], tasks, official) is False
    only_b = selection.model_copy(update={"keep_sites_by_client": {"qb-2": ["kb"]}})
    assert selection_keeps_resource(["b"], tasks, only_b) is True
    assert selection_keeps_resource(["b"], tasks, only_b.model_copy(update={"keep_official_only": True})) is False


def test_official_only_allows_non_official_cross_seed_at_kept_site():
    snapshot = fixture_snapshot()
    site_host = "t.audiences.me"
    snapshot["trackers"] = [{"id": "one", "host": site_host, "hashes": [A, B]}]
    # ADWeb belongs to audiences; CHDBits belongs to another catalog station.
    for task in snapshot["torrents"]:
        task["name"] = "Movie.2024.1080p.BluRay.x264-ADWeb"
    result = analyze(snapshot, Policy())
    group, = result["cross_seed"]["resources"]
    assert group["sites"] == ["ptd:audiences"]
    assert all(task["official"] for task in result["tasks"])
    with pytest.raises(ValueError, match="官种"):
        make_plan(snapshot, Policy(), Selection(resource_ids=[group["id"]], keep_sites=["ptd:audiences"], keep_official_only=True))
    for task in snapshot["torrents"]:
        task["name"] = "Movie.2024.1080p.BluRay.x264-CHDBits"
    result = analyze(snapshot, Policy())
    group, = result["cross_seed"]["resources"]
    assert all(not task["official"] for task in result["tasks"])
    with pytest.raises(ValueError, match="保留的站点"):
        make_plan(snapshot, Policy(), Selection(resource_ids=[group["id"]], keep_sites=["ptd:audiences"]))
    plan = make_plan(snapshot, Policy(), Selection(resource_ids=[group["id"]], keep_sites=["ptd:audiences"], keep_official_only=True))
    assert sorted(plan["hashes"]) == sorted([A, B])


def test_bonus_official_check_supports_resolved_groups_and_legacy_shape():
    assert _is_official_for_site({"release": {"groups": [{"group": "ADWeb", "site_id": "ptd:audiences"}]}}, "ptd:audiences")
    assert not _is_official_for_site({"release": {"groups": [{"group": "ADWeb", "site_id": "ptd:audiences"}]}}, "ptd:mteam")
    assert _is_official_for_site({"release": {"official": True, "site_id": "ptd:hdhome"}}, "ptd:hdhome")


def test_selection_site_modes_override_global_official_switch():
    tasks = {
        "m": {"client_id": "qb", "sites": ["mteam"], "release": {"sites": ["audiences"]}},  # cross-seed at mteam, not official
        "a": {"client_id": "qb", "sites": ["audiences"], "release": {"sites": ["audiences"]}},
        "u": {"client_id": "qb", "sites": ["ubits"], "release": {"sites": ["audiences"]}},  # non-official at ubits
    }
    base = Selection(keep_sites=["mteam", "audiences", "ubits"], keep_official_only=True)
    # Global official-only: mteam task (non-official) is not kept, audiences official is kept
    assert selection_keeps_resource(["m"], tasks, base) is False
    assert selection_keeps_resource(["a"], tasks, base) is True
    # mteam set to whole-site keep: its cross-seed task is now protected
    keep_mteam = base.model_copy(update={"keep_site_modes": {"mteam": "all"}})
    assert selection_keeps_resource(["m"], tasks, keep_mteam) is True
    assert selection_keeps_resource(["a"], tasks, keep_mteam) is True
    # Global switch off but audiences explicitly official-only: official task kept, others not in keep list
    off = Selection(keep_sites=["audiences"], keep_site_modes={"audiences": "official"})
    assert selection_keeps_resource(["a"], tasks, off) is True
    assert selection_keeps_resource(["u"], tasks, off) is False
    assert selection_keeps_resource(["m"], tasks, off) is False
