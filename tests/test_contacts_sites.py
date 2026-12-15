from autoapply.contacts import has_contacts, merge_contacts, parse_contacts
from autoapply.sites import SkipSites, host_of, site_of


def test_parse_contacts():
    c = parse_contacts("Пиши @jane_hr или hr@acme.io, telegram: bob_recruiter, пост: https://t.me/jobs_ch/123 "
                       "Apply: https://jobs.lever.co/acme/1", ["https://hirify.me/jobs/1"])
    assert "@jane_hr" in c["tg"] and "@bob_recruiter" in c["tg"]
    assert c["emails"] == ["hr@acme.io"]
    assert c["posts"] == ["https://t.me/jobs_ch/123"]
    assert c["urls"] == ["https://jobs.lever.co/acme/1"]
    assert has_contacts(c)


def test_bots_and_channels_are_not_contacts():
    c = parse_contacts("@hirifyme_bot @some_bot t.me/joinchat/abc", [])
    assert c["tg"] == []


def test_merge():
    m = merge_contacts({"tg": ["@a"]}, {"tg": ["@a", "@b"], "emails": ["x@y.z"]})
    assert m["tg"] == ["@a", "@b"] and m["emails"] == ["x@y.z"]


def test_sites(tmp_path):
    assert host_of("https://www.Example.com/x") == "example.com"
    assert site_of("https://jobs.lever.co/acme") == "lever.co"
    assert site_of("spb.hh.ru") == "hh.ru"
    assert site_of("foo.co.uk") == "foo.co.uk"
    sk = SkipSites(["hh.ru"], tmp_path / "skip.txt")
    assert sk.match("https://spb.hh.ru/vacancy/1") == "hh.ru"
    assert sk.add("https://boards.greenhouse.io/x") == "greenhouse.io"
    assert SkipSites([], tmp_path / "skip.txt").match("boards.greenhouse.io") == "greenhouse.io"
    assert sk.add("https://hirify.me/jobs/1") is None  # the bot needs this site
