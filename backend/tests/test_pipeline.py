from datetime import datetime, timedelta, timezone

from app.models import RawItem
from app.pipeline import suppression
from app.pipeline.contacts import extract_emails, extract_websites
from app.pipeline.dedup import NearDupIndex, fingerprint, hamming, simhash
from app.pipeline.ingest import SourceStats, process_items
from app.pipeline.normalize import canonical_url, detect_remote, extract_keywords, guess_company

NOW = datetime.now(timezone.utc)
BODY = ("We need a contractor to build a Flutter mobile app and a Node.js API for our clinic booking system. "
        "Remote is fine, budget about $10k, timeline three months. Email jobs@clinic.test to apply.")


def raw(sid, text=BODY, title="Clinic | Flutter contractor | Remote", days=1, source="hn", author="alice"):
    return RawItem(source=source, source_id=sid, url=f"https://x.test/{sid}?utm_source=hn", title=title,
                   text=text, author=author, posted_at=NOW - timedelta(days=days) if days is not None else None,
                   date_source="platform_created")


# --- normalisation & contacts ----------------------------------------------------

def test_canonical_url_strips_tracking_and_www():
    assert canonical_url("http://www.Example.com/a/?utm_source=x&b=2&a=1#frag") == "https://example.com/a?a=1&b=2"
    assert canonical_url("ftp://x") is None


def test_email_extraction_including_obfuscated():
    t = "Mail jobs@acme.test or hr [at] acme [dot] test, not me@example.com"
    assert extract_emails(t) == ["hr@acme.test", "jobs@acme.test"]


def test_websites_ignore_platform_links():
    t = "See https://www.acme.test/careers and https://news.ycombinator.com/item?id=1"
    assert extract_websites(t) == ["https://acme.test"]


def test_keywords_remote_company():
    assert {"mobile", "node", "budget"} <= set(extract_keywords(BODY))
    assert detect_remote("Remote OK") is True and detect_remote("onsite only, no remote") is False
    assert guess_company("Acme | Dev | NYC", "hn_whoishiring") == "Acme"


# --- dedup -------------------------------------------------------------------------

def test_simhash_close_for_small_edit_far_for_different_text():
    a = simhash(BODY)
    b = simhash("UPDATE: " + BODY)
    c = simhash("Senior data engineer, full-time, Berlin office, Spark and Airflow, salary and equity package.")
    assert hamming(a, b) < hamming(a, c)


def test_fingerprint_ignores_case_and_urls():
    assert fingerprint("T", "Hello World https://a.test") == fingerprint("t", "hello   world")


# --- ingest --------------------------------------------------------------------------

def run(db, settings, items):
    st = SourceStats()
    process_items(db, settings, items, st, NearDupIndex())
    return st


def test_ingest_filters(db, settings):
    items = [
        raw("1"),
        raw("2", source="reddit", author="bob"),                       # exact cross-post
        raw("3", text="Still hiring! " + BODY, author="carol"),         # near duplicate
        raw("4", text="Old post " + BODY.replace("Flutter", "Laravel"), days=90),  # stale
        raw("5", days=None),                                             # undated
        raw("6", text="hi", title="x"),                                  # too short
    ]
    st = run(db, settings, items)
    assert (st.inserted, st.dup_exact, st.dup_near, st.stale, st.undated, st.too_short) == (1, 1, 1, 1, 1, 1)
    lead = db.leads.find_one()
    assert lead["contact"]["emails"] == ["jobs@clinic.test"]
    assert lead["seen_count"] == 3 and set(lead["also_seen_in"]) == {"reddit", "hn"}
    assert lead["canonical_url"] == "https://x.test/1"


def test_rerun_counts_same_item_not_duplicate_insert(db, settings):
    run(db, settings, [raw("1")])
    st = run(db, settings, [raw("1")])
    assert st.dup_same_item == 1 and db.leads.count_documents({}) == 1


def test_suppressed_contact_is_never_stored(db, settings):
    suppression.add(db, "clinic.test", "opt-out")
    st = run(db, settings, [raw("1")])
    assert st.suppressed == 1 and db.leads.count_documents({}) == 0
    # only a hash is stored
    assert "clinic" not in str(db.suppression.find_one())


def test_purge_on_deletion_request(db, settings):
    run(db, settings, [raw("1")])
    assert suppression.purge_lead_data(db, "jobs@clinic.test") == 1


def test_undated_is_always_rejected_even_for_agent_reach(db, settings):
    item = raw("5", days=None, source="ar_web_dev_partner")
    st = run(db, settings, [item])
    assert st.inserted == 0 and st.undated == 1
    assert db.raw_items.find_one()["rejected_reason"] == "missing_publication_date"


def test_same_url_from_two_sources_is_one_lead(db, settings):
    a = raw("1", source="reddit_hiring")
    b = raw("t3_1", source="ar_reddit_hiring", text="Different snippet text from the search engine index, "
                                                     "long enough to pass the length filter easily.")
    b.url = "https://www.x.test/1/"  # same post, different URL spelling
    st = run(db, settings, [a, b])
    assert st.inserted == 1 and st.dup_url == 1
    assert db.leads.find_one()["seen_count"] == 2


def test_templated_github_issues_are_not_merged(db, settings):
    tpl = ("## Bounty\nThis issue has a $%d bounty. To claim it, open a pull request that fixes the issue and "
           "include /claim in the description. Payment is made after merge. Task: %s")
    a = raw("g1", text=tpl % (50, "fix login crash on Android"), title="Fix login crash", source="gh", author="bot")
    b = raw("g2", text=tpl % (80, "add dark mode to settings page"), title="Add dark mode", source="gh", author="bot")
    st = run(db, settings, [a, b])
    assert st.inserted == 2 and st.dup_near == 0


def test_near_dedup_can_be_disabled_per_source(db, settings):
    st = SourceStats()
    items = [raw("1"), raw("3", text="Still hiring! " + BODY, author="carol")]
    process_items(db, settings, items, st, NearDupIndex(), near_dedup=False)
    assert st.inserted == 2
