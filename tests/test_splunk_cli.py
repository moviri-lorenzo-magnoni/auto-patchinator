"""Tests for splunk_cli.py's pure parsing helpers, against real captured
`splunk show shcluster-status --verbose` output (prdrmlbbspksh01, 2026-09-16, see
TODO.md) - trimmed to 2 members but structurally verbatim, CRLF line endings
included since that's exactly what tripped this up live the first time."""
from auto_patchinator.executor.splunk_cli import (
    find_member,
    member_health,
    normalize_line_endings,
    parse_captain,
    parse_member_info,
    parse_shcluster_members,
    scheduling_active,
    sync_problems,
)

# \r\n throughout, matching the real raw SSH output exactly - the bug this session
# was a regex silently failing to match because of the stray \r.
REAL_MEMBERS_OUTPUT = (
    " Captain:\r\n"
    "\t\t               dynamic_captain : 1\r\n"
    "\t\t                         label : prdmilbbspksh04.sky.local\r\n"
    "\r\n"
    " Cluster Manager(s):\r\n"
    "\thttps://prdmilbbspkdp01:8089\t\tsplunk_version: 9.4.15\r\n"
    "\r\n"
    " Members: \r\n"
    "\tprdrmlbbspksh05.sky.local\r\n"
    "\t\t                kvstore_status : ready\r\n"
    "\t\t                         label : prdrmlbbspksh05.sky.local\r\n"
    "\t\t              out_of_sync_node : 0\r\n"
    "\t\t             preferred_captain : 0\r\n"
    "\t\treported_preexisting_artifacts : 1\r\n"
    "\t\t              restart_required : 0\r\n"
    "\t\t                splunk_version : 9.4.15\r\n"
    "\t\t                        status : Up\r\n"
    "\tprdrmlbbspksh02.sky.local\r\n"
    "\t\t                kvstore_status : ready\r\n"
    "\t\t                         label : prdrmlbbspksh02.sky.local\r\n"
    "\t\t              out_of_sync_node : 0\r\n"
    "\t\t             preferred_captain : 0\r\n"
    "\t\treported_preexisting_artifacts : 1\r\n"
    "\t\t              restart_required : 0\r\n"
    "\t\t                splunk_version : 9.4.15\r\n"
    "\t\t                        status : Up\r\n"
)


def test_normalize_line_endings_strips_crlf():
    assert normalize_line_endings("a\r\nb\r\n") == "a\nb\n"


def test_parse_shcluster_members_extracts_every_member_and_field():
    members = parse_shcluster_members(REAL_MEMBERS_OUTPUT)
    assert set(members) == {"prdrmlbbspksh05.sky.local", "prdrmlbbspksh02.sky.local"}
    assert members["prdrmlbbspksh05.sky.local"]["status"] == "Up"
    assert members["prdrmlbbspksh05.sky.local"]["out_of_sync_node"] == "0"
    assert members["prdrmlbbspksh05.sky.local"]["restart_required"] == "0"
    assert members["prdrmlbbspksh05.sky.local"]["kvstore_status"] == "ready"


def test_parse_shcluster_members_does_not_pick_up_the_captain_section():
    members = parse_shcluster_members(REAL_MEMBERS_OUTPUT)
    assert "label" not in members  # would indicate the Captain: section leaked in
    assert all("dynamic_captain" not in fields for fields in members.values())


def test_parse_captain_extracts_the_captain_section_fields():
    fields = parse_captain(REAL_MEMBERS_OUTPUT)
    assert fields["dynamic_captain"] == "1"
    assert fields["label"] == "prdmilbbspksh04.sky.local"


def test_parse_captain_does_not_pick_up_members_section():
    fields = parse_captain(REAL_MEMBERS_OUTPUT)
    assert fields.get("label") == "prdmilbbspksh04.sky.local"  # the captain's, not a member's
    assert "status" not in fields  # a Members:-only field never leaks in


def test_parse_captain_empty_when_no_captain_section():
    assert parse_captain("no captain info here at all") == {}


def test_find_member_matches_short_hostname_against_fqdn_key():
    members = parse_shcluster_members(REAL_MEMBERS_OUTPUT)
    fields = find_member(members, "prdrmlbbspksh05")
    assert fields is not None
    assert fields["status"] == "Up"


def test_find_member_does_not_substring_match():
    members = {"prdrmlbbspksh010.sky.local": {"status": "Up"}}
    assert find_member(members, "prdrmlbbspksh01") is None


def test_find_member_returns_none_when_absent():
    members = parse_shcluster_members(REAL_MEMBERS_OUTPUT)
    assert find_member(members, "someotherhost") is None


def test_member_health_healthy_case():
    members = parse_shcluster_members(REAL_MEMBERS_OUTPUT)
    healthy, description = member_health(find_member(members, "prdrmlbbspksh05"))
    assert healthy is True
    assert "status='Up'" in description


def test_member_health_unhealthy_case():
    fields = {"status": "Up", "out_of_sync_node": "1", "restart_required": "0"}
    healthy, description = member_health(fields)
    assert healthy is False
    assert "out_of_sync_node='1'" in description


def test_member_health_missing_member():
    healthy, description = member_health(None)
    assert healthy is False
    assert "not found" in description


# Real captured `splunk list shcluster-member-info` output shape (2026-10-22) - tight
# "key:value", no padding spaces, unlike shcluster-status's right-aligned "key : value".
REAL_MEMBER_INFO_OUTPUT = (
    "\t\tactive_historical_search_count:7\r\n"
    "\t\tactive_realtime_search_count:0\r\n"
)


def test_parse_member_info_tight_colon_spacing():
    fields = parse_member_info(REAL_MEMBER_INFO_OUTPUT)
    assert fields["active_historical_search_count"] == "7"
    assert fields["active_realtime_search_count"] == "0"


def test_parse_member_info_also_accepts_padded_colon_spacing():
    fields = parse_member_info("\t\t active_historical_search_count : 3 \r\n")
    assert fields["active_historical_search_count"] == "3"


def test_scheduling_active_true_when_nonzero():
    active, description = scheduling_active({"active_historical_search_count": "7"})
    assert active is True
    assert "active_historical_search_count=7" in description


def test_scheduling_active_false_when_zero():
    active, description = scheduling_active({"active_historical_search_count": "0"})
    assert active is False
    assert "active_historical_search_count=0" in description


def test_scheduling_active_false_when_field_missing():
    active, description = scheduling_active({})
    assert active is False
    assert "missing" in description


def test_scheduling_active_false_when_not_a_number():
    active, description = scheduling_active({"active_historical_search_count": "n/a"})
    assert active is False
    assert "not a number" in description


# ---------------------------------------------------------------------------
# sync_problems - the SHC sync check's pure comparison (cluster view vs the hosts
# that should be members). Built on the same real member-block shape as above.
# ---------------------------------------------------------------------------

def _two_members(out_of_sync_05="0", status_02="Up", restart_02="0"):
    output = REAL_MEMBERS_OUTPUT.replace("out_of_sync_node : 0", f"out_of_sync_node : {out_of_sync_05}", 1)
    # the second member (prdrmlbbspksh02) is the last block: patch its status/restart lines
    head, _, tail = output.rpartition("prdrmlbbspksh02.sky.local\r\n")
    tail = tail.replace("status : Up", f"status : {status_02}").replace(
        "restart_required : 0", f"restart_required : {restart_02}"
    )
    return parse_shcluster_members(head + "prdrmlbbspksh02.sky.local\r\n" + tail)


def test_sync_problems_clean_cluster_is_ok():
    report = sync_problems(_two_members(), ["prdrmlbbspksh05", "prdrmlbbspksh02"])
    assert report.ok
    assert report.needs_resync == () and report.not_up == ()


def test_sync_problems_member_not_listed_needs_resync():
    """The prdrmlbbspksh03 signature of 2026-11-19: the captain just does not list it."""
    report = sync_problems(_two_members(), ["prdrmlbbspksh05", "prdrmlbbspksh03"])
    assert not report.ok
    assert [h for h, _ in report.needs_resync] == ["prdrmlbbspksh03"]
    assert "not registered" in report.needs_resync[0][1]
    assert report.not_up == ()


def test_sync_problems_out_of_sync_node_needs_resync():
    report = sync_problems(_two_members(out_of_sync_05="1"), ["prdrmlbbspksh05", "prdrmlbbspksh02"])
    assert [h for h, _ in report.needs_resync] == ["prdrmlbbspksh05"]
    assert "out_of_sync_node='1'" in report.needs_resync[0][1]


def test_sync_problems_down_member_is_not_up_not_a_resync_case():
    report = sync_problems(_two_members(status_02="Down"), ["prdrmlbbspksh05", "prdrmlbbspksh02"])
    assert report.needs_resync == ()
    assert [h for h, _ in report.not_up] == ["prdrmlbbspksh02"]
    assert not report.ok


def test_sync_problems_out_of_sync_wins_over_status():
    """Listed under needs_resync only, not twice."""
    members = _two_members(out_of_sync_05="1")
    members["prdrmlbbspksh05.sky.local"]["status"] = "Down"
    report = sync_problems(members, ["prdrmlbbspksh05"])
    assert [h for h, _ in report.needs_resync] == ["prdrmlbbspksh05"]
    assert report.not_up == ()


def test_sync_problems_ignores_restart_required():
    report = sync_problems(_two_members(restart_02="1"), ["prdrmlbbspksh05", "prdrmlbbspksh02"])
    assert report.ok
