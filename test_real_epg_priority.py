"""Real schedules must beat placeholders under the same stable XMLTV ID."""
import csv
import io
import tempfile
import unittest
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace
from xml.etree import ElementTree as ET

from build import (clean_name, id_valid, market_of, Feed, inspect_feed,
                   add_targeted_gap_aliases, gap_programme_element, compact_xmltv,
                   unmatched_guide_ids, inventory_verification)
from xtream_ppv import parse_m3u_inventory
from dashboard_data import make_dashboard
from name_matching import compact_index
from provider_epg import emit_provider_programmes
from real_epg_priority import genuine_source, resolve_placeholder_programmes


class RealEpgPriorityTests(unittest.TestCase):
    def setUp(self):
        self.feeds = [SimpleNamespace(label="DE", market="DE"),
                      SimpleNamespace(label="GR", market="GR"),
                      SimpleNamespace(label="US", market="US")]
        self.kika = self.channel("Kika.de", "KiKA", 0, 15)
        self.disney = self.channel("DisneyChannel.de", "Disney Channel", 0, 25)
        self.zdf = self.channel("zdf.de", "ZDF", 0, 20)
        self.us_disney = self.channel("DisneyChannel.us", "Disney Channel", 2, 20)
        self.by_id = {x.id.casefold(): x
                      for x in [self.kika, self.disney, self.zdf, self.us_disney]}
        self.by_name = defaultdict(list)
        for channel in self.by_id.values():
            for n in channel.norm_names:
                self.by_name[n].append(channel)
        self.by_compact = compact_index(self.by_name)

    @staticmethod
    def channel(xmltv_id, name, feed, programmes):
        return SimpleNamespace(
            id=xmltv_id, feed=feed, programmes=programmes,
            names=(name,), norm_names=frozenset({clean_name(name)}),
            element=ET.Element("channel", {"id": xmltv_id}))

    def match(self, name, provider_id="", region=""):
        return genuine_source({"name": name, "epg_channel_id": provider_id,
                               "region": region},
                              by_id=self.by_id, by_name=self.by_name,
                              by_compact=self.by_compact, feeds=self.feeds,
                              clean_name=clean_name, id_valid=id_valid)

    def test_named_kids_and_disney_use_real_broadcast_guide(self):
        self.assertIs(self.match("DE: KIKA HD"), self.kika)
        self.assertIs(self.match("DE: DISNEY CHANNEL HD"), self.disney)
        self.assertIs(self.match("PRIME: KIKA RAW"), self.kika)
        self.assertIs(self.match("JOYN: KIKA RAW"), self.kika)
        self.assertIs(self.match("US: DISNEY CHANNEL HD"), self.us_disney)
        self.assertIs(self.match("DE: KIKA HD", "Kika.de"), self.kika)

    def test_wrong_country_or_unrelated_channel_never_promoted(self):
        self.assertIsNone(self.match("GR: DISNEY CHANNEL HD"))
        self.assertIsNone(self.match("DE: DISNEY CHANNEL WEST HD"))
        self.assertIsNone(self.match("DE: ZDFINFO HD"))
        self.assertIsNone(self.match("AT&T: DISNEY CHANNEL HD"))
        # A wrong direct provider ID must not override an exact trusted name.
        self.assertIs(self.match("DE: DISNEY CHANNEL HD", "zdf.de"), self.disney)

    def test_ambiguous_real_guides_and_missing_programmes_stay_placeholder(self):
        duplicate = self.channel("KikaAlt.de", "KiKA", 0, 99)
        by_name = dict(self.by_name)
        by_name["KIKA"] = [self.kika, duplicate]
        source = genuine_source(
            {"name": "DE: KIKA HD"}, by_id=self.by_id, by_name=by_name,
            by_compact=compact_index(by_name), feeds=self.feeds,
            clean_name=clean_name, id_valid=id_valid)
        self.assertIsNone(source)
        no_schedule = self.channel("NoGuide.de", "TEST TV", 0, 0)
        source = genuine_source(
            {"name": "DE: TEST TV"}, by_id={"noguide.de": no_schedule},
            by_name={"TEST TV": [no_schedule]},
            by_compact=compact_index({"TEST TV": [no_schedule]}),
            feeds=self.feeds, clean_name=clean_name, id_valid=id_valid)
        self.assertIsNone(source)

    def test_preserve_existing_id_when_real_programme_found(self):
        rows = [
            {"id": "named.static.kika", "name": "DE: KIKA HD", "category_id": "334"},
            {"id": "named.live.disney", "name": "DE: DISNEY CHANNEL HD", "category_id": "334"},
            {"id": "always.old", "name": "US: DISNEY CHANNEL HD", "category_id": "999"},
            {"id": "ppv.live.unknown", "name": "DE: UNLISTED MATCH 2026", "category_id": "101"},
            {"id": "named.static.missing", "name": "DE: UNKNOWN FILM 4K", "category_id": "332"},
            {"id": "always.provider", "name": "GR: GUIDE WITH PROVIDER ID",
             "epg_channel_id": "provider.gr", "category_id": "1470"},
            {"id": "always.ts", "name": "GR: NO GUIDE", "epg_channel_id": "TS", "category_id": "1470"},
        ]
        public, provider = resolve_placeholder_programmes(
            rows, by_id=self.by_id, by_name=self.by_name,
            by_compact=self.by_compact, feeds=self.feeds,
            clean_name=clean_name, id_valid=id_valid,
            provider_fallback_ids={"provider.gr": "Provider.gr"})
        self.assertEqual(set(public), {"named.static.kika", "named.live.disney", "always.old"})
        self.assertEqual(public["named.static.kika"].id, "Kika.de")
        self.assertEqual(provider, {"always.provider": "Provider.gr"})
        self.assertNotIn("ppv.live.unknown", public)
        self.assertNotIn("named.static.missing", public)

    def test_dashboard_live_real_id_does_not_duplicate_old_inventory_row(self):
        with tempfile.TemporaryDirectory() as tmp:
            inv = Path(tmp) / "inventory.csv"
            out = Path(tmp) / "dashboard.json"
            with inv.open("w", encoding="utf-8", newline="") as handle:
                writer = csv.DictWriter(handle, fieldnames=["name", "epg_channel_id", "category_id"])
                writer.writeheader()
                writer.writerow({"name": "## COSMOTE FILM 24/7", "epg_channel_id": "", "category_id": "1470"})
                writer.writerow({"name": "GR: MOVIE OLD", "epg_channel_id": "Provider.gr",
                                 "category_id": "1470"})
            report = make_dashboard(
                inventory_path=inv, output_path=out,
                ppv_rows=[],
                always_on_rows=[{
                    "id": "always.old", "name": "GR: MOVIE NEW",
                    "category_id": "1470", "source": "live",
                    "epg_channel_id": "Provider.gr"}],
                named_rows=[], by_id=self.by_id,
                by_name=self.by_name, by_compact=self.by_compact,
                aliases={}, feeds=self.feeds, clean_name=clean_name,
                market_of=market_of, best=lambda *args: None,
                id_valid=id_valid, live_ppv=True, live_all_placeholders=True,
                static_always_names={"GR: MOVIE OLD"},
                real_placeholder_ids={"always.old"})
            self.assertEqual(report["total"], 1)
            self.assertEqual(report["rows"][0][0], "GR: MOVIE NEW")
            self.assertEqual(report["rows"][0][4:6], ["always.old", "programm"])

    def test_verified_epg_spelling_variants_recover_only_two_checked_ids(self):
        from types import SimpleNamespace
        alpha = self.channel("ALPHA.gr", "GR - ALPHA", 1, 15)
        euro = self.channel("Eurosport1.de", "DE - Eurosport 1", 0, 20)
        with tempfile.TemporaryDirectory() as tmp:
            inv, out = Path(tmp) / "inventory.csv", Path(tmp) / "dashboard.json"
            entries = [
                ("GR: ALPH ᴴᴰ", "ALPHA.gr", "4"),
                ("DE: EURO SPORT 1 ᴿᴬᵂ", "Eurosport1.de", "2032"),
                ("DE: EURO SPORT 2 ᴿᴬᵂ", "Eurosport1.de", "2032"),
            ]
            with inv.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(
                    f, fieldnames=["name", "epg_channel_id", "category_id"])
                writer.writeheader()
                for name, epg_id, category in entries:
                    writer.writerow({"name": name, "epg_channel_id": epg_id,
                                     "category_id": category})
            report = make_dashboard(
                inventory_path=inv, output_path=out, ppv_rows=[],
                always_on_rows=[], named_rows=[],
                by_id={"alpha.gr": alpha, "eurosport1.de": euro},
                by_name={}, by_compact={}, aliases={}, feeds=self.feeds,
                clean_name=clean_name, market_of=market_of,
                best=lambda *args: None, id_valid=id_valid, live_ppv=False,
            )
            statuses = {r[0]: (r[4], r[5]) for r in report["rows"]}
            self.assertEqual(statuses["GR: ALPH ᴴᴰ"],
                             ("ALPHA.gr", "programm"))
            self.assertEqual(statuses["DE: EURO SPORT 1 ᴿᴬᵂ"],
                             ("Eurosport1.de", "programm"))
            self.assertEqual(statuses["DE: EURO SPORT 2 ᴿᴬᵂ"][1], "pruefen")

    def test_owner_confirmed_dazn_bar_guides_map_only_exact_bar_1_and_2(self):
        dazn1 = self.channel("DAZN1.de", "DAZN 1", 0, 42)
        dazn2 = self.channel("DAZN2.de", "DAZN 2", 0, 38)
        with tempfile.TemporaryDirectory() as tmp:
            inv, output = Path(tmp) / "inventory.csv", Path(tmp) / "dashboard.json"
            entries = [
                ("DE: DAZN BAR 1 HEVC", "DAZN.de", "509"),
                ("DE: DAZN BAR 2 HEVC", "DAZN2.de", "509"),
                ("DE: DAZN BAR 3 HEVC", "DAZN1.de", "509"),
                ("DE: DAZN BAR 10 HEVC", "DAZN1.de", "509"),
            ]
            with inv.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(
                    f, fieldnames=["name", "epg_channel_id", "category_id"])
                writer.writeheader()
                for name, epg_id, cat_id in entries:
                    writer.writerow({"name": name, "epg_channel_id": epg_id,
                                     "category_id": cat_id})
            report = make_dashboard(
                inventory_path=inv, output_path=output,
                ppv_rows=[], always_on_rows=[], named_rows=[],
                by_id={"dazn1.de": dazn1, "dazn2.de": dazn2},
                by_name={"DAZN1": [dazn1], "DAZN2": [dazn2]},
                by_compact={}, aliases={}, feeds=self.feeds,
                clean_name=clean_name, market_of=market_of,
                best=lambda *args: None, id_valid=id_valid, live_ppv=False,
            )
            rows = {r[0]: r for r in report["rows"]}
            self.assertEqual(rows["DE: DAZN BAR 1 HEVC"][3:6],
                             ["DAZN.de", "DAZN1.de", "programm"])
            self.assertEqual(rows["DE: DAZN BAR 2 HEVC"][3:6],
                             ["DAZN2.de", "DAZN2.de", "programm"])
            for name in ("DE: DAZN BAR 3 HEVC", "DE: DAZN BAR 10 HEVC"):
                self.assertEqual(rows[name][5], "pruefen")

    def test_confirmed_bar_stays_unverified_without_real_guide_programmes(self):
        empty = self.channel("DAZN1.de", "DAZN 1", 0, 0)
        with tempfile.TemporaryDirectory() as tmp:
            inv, output = Path(tmp) / "inventory.csv", Path(tmp) / "dashboard.json"
            with inv.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=["name","epg_channel_id","category_id"])
                writer.writeheader()
                writer.writerow({"name":"DE: DAZN BAR 1 HEVC",
                                 "epg_channel_id":"DAZN.de","category_id":"509"})
            report = make_dashboard(
                inventory_path=inv, output_path=output,
                ppv_rows=[], always_on_rows=[], named_rows=[],
                by_id={"dazn1.de":empty}, by_name={"DAZN1":[empty]},
                by_compact={}, aliases={}, feeds=self.feeds,
                clean_name=clean_name, market_of=market_of,
                best=lambda *args: None, id_valid=id_valid, live_ppv=False,
            )
            self.assertNotEqual(report["rows"][0][5], "programm")

    def test_provider_xmltv_copies_only_real_titles_to_stable_alias(self):
        doc = (
            '<tv><channel id="Provider.gr"><display-name>Provider</display-name></channel>'
            '<programme channel="Provider.gr" start="20261118000000 +0000" '
            'stop="20261118010000 +0000"><title>Actual programme</title>'
            '<icon src="https://private.example/token"/></programme></tv>'
        )
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "source.xml"
            path.write_text(doc, encoding="utf-8")
            out = io.BytesIO()
            amount = emit_provider_programmes(
                path, out, {"provider.gr": "Provider.gr"},
                aliases_by_source={"provider.gr": {"always.oldprovider"}})
            self.assertEqual(amount, 2)
            result = ET.fromstring(b"<tv>" + out.getvalue() + b"</tv>")
            self.assertEqual(
                {x.get("channel") for x in result.findall("programme")},
                {"Provider.gr", "always.oldprovider"})
            self.assertTrue(all(p.findtext("title") == "Actual programme"
                                for p in result.findall("programme")))
            self.assertNotIn(b"private.example", out.getvalue())

    def test_webapp_counts_promoted_and_unpromoted_placeholders_correctly(self):
        with tempfile.TemporaryDirectory() as tmp:
            inv = Path(tmp) / "inventory.csv"
            out = Path(tmp) / "dashboard.json"
            with inv.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=["name", "epg_channel_id", "category_id"])
                writer.writeheader()
                writer.writerow({"name": "## KIDS HD/4K", "epg_channel_id": "", "category_id": "334"})
                writer.writerow({"name": "DE: KIKA HD", "epg_channel_id": "Kika.de", "category_id": "334"})
                writer.writerow({"name": "DE: NOT ON TV", "epg_channel_id": "", "category_id": "334"})
            rows = [
                {"id": "named.static.kika", "name": "DE: KIKA HD", "category_id": "334", "source": "static"},
                {"id": "named.static.unknown", "name": "DE: NOT ON TV", "category_id": "334", "source": "static"},
            ]
            report = make_dashboard(
                inventory_path=inv, output_path=out,
                ppv_rows=[], always_on_rows=[], named_rows=rows,
                by_id=self.by_id, by_name=self.by_name, by_compact=self.by_compact,
                aliases={}, feeds=self.feeds, clean_name=clean_name,
                market_of=market_of, best=lambda *args: None,
                id_valid=id_valid, live_ppv=False,
                real_placeholder_ids={"named.static.kika"})
            statuses = {row[0]: (row[4], row[5]) for row in report["rows"]}
            self.assertEqual(statuses["DE: KIKA HD"], ("named.static.kika", "programm"))
            self.assertEqual(statuses["DE: NOT ON TV"],
                             ("named.static.unknown", "platzhalter"))
            self.assertEqual(report["counts"]["programm"], 1)
            self.assertEqual(report["counts"]["platzhalter"], 1)


class TargetedGapTests(unittest.TestCase):
    def test_only_audited_fresh_entries_and_no_provider_override(self):
        from datetime import datetime, timezone
        import hashlib
        now = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)
        name = "JOYN: DF1-DE-HD ᴿᴬᵂ"
        doc = (
            '<tv><channel id="DF1.de"><display-name>DF1 DE</display-name></channel>'
            '<channel id="unrelated.de"><display-name>Unrelated</display-name></channel>'
            '<programme channel="DF1.de" start="20261207120000 +0000" stop="20261207130000 +0000">'
            '<title>Actual show</title><desc>Do not copy</desc></programme>'
            '<programme channel="DF1.de" start="20261207130000 +0000" stop="20261207140000 +0000">'
            '<title>No EPG</title></programme>'
            '<programme channel="DF1.de" start="20261206120000 +0000" stop="20261206130000 +0000">'
            '<title>Yesterday</title></programme>'
            '<programme channel="unrelated.de" start="20261207120000 +0000" stop="20261207130000 +0000">'
            '<title>Other show</title></programme></tv>')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feed.xml"
            path.write_text(doc, encoding="utf-8")
            feed = Feed("DE-OPENEPG-GAPS", "DE", "test", path)
            channels = inspect_feed(feed, 0, gap_now=now)
            self.assertEqual(set(channels), {"DF1.de"})
            self.assertEqual(channels["DF1.de"].programmes, 1)
            alias = "personal." + hashlib.sha256(name.encode("utf-8")).hexdigest()[:16]
            row = {"name": name, "epg_channel_id": ""}
            for rows, protected in (([row], {"df1.de"}),
                                    ([dict(row, epg_channel_id="provider.de")], set())):
                self.assertEqual(add_targeted_gap_aliases(
                    rows, [feed], [channels], {}, {}, defaultdict(set), protected), 0)
            by_id, aliases, display = {}, {}, defaultdict(set)
            self.assertEqual(add_targeted_gap_aliases(
                [row], [feed], [channels], by_id, aliases, display, set()), 1)
            self.assertIs(aliases[alias], channels["DF1.de"])
            self.assertEqual(add_targeted_gap_aliases(
                [row], [feed], [channels], by_id, aliases, display, set()), 0)
            self.assertIsNone(gap_programme_element(
                ET.fromstring(doc).find("programme")).find("desc"))
            inv = Path(tmp) / "inventory.csv"
            out = Path(tmp) / "dashboard.json"
            with inv.open("w", newline="", encoding="utf-8") as f:
                writer = csv.DictWriter(f, fieldnames=["name", "category_id", "epg_channel_id"])
                writer.writeheader()
                writer.writerow(dict(row, category_id="1357"))
            report = make_dashboard(
                inventory_path=inv, output_path=out, ppv_rows=[], always_on_rows=[], named_rows=[],
                by_id=by_id, by_name={}, aliases=aliases, feeds=[feed],
                clean_name=clean_name, market_of=market_of, best=lambda *a: None,
                id_valid=id_valid, live_ppv=False)
            self.assertEqual(report["rows"][0][4:6], [alias, "programm"])


class LosslessCompactionTests(unittest.TestCase):
    def test_exact_duplicates_only_and_preserve_ids_metadata(self):
        import gzip
        a = '<programme channel="a" start="20261207120000 +0000" stop="20261207130000 +0000"><title>Show</title><desc>Full description</desc></programme>'
        b = a.replace('channel="a"', 'channel="b"')
        c = a.replace('Full description', 'Different description')
        d = a.replace('20261207120000', '20261207110000')
        original = ('<tv generator-info-name="test"><channel id="a"><display-name>A</display-name></channel>'
                    '<channel id="b"><display-name>B</display-name></channel>' +
                    a * 100 + b + c + d + '</tv>')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "epg.xml.gz"
            with gzip.open(path, "wb", compresslevel=6) as out:
                out.write(original.encode())
            stats = compact_xmltv(path)
            self.assertTrue(stats["applied"])
            self.assertEqual(stats["exact_duplicate_programmes_removed"], 99)
            self.assertLess(stats["compressed_bytes_after"], stats["compressed_bytes_before"])
            with gzip.open(path, "rb") as source:
                result = ET.parse(source).getroot()
            self.assertEqual(result.get("generator-info-name"), "test")
            self.assertEqual([x.get("id") for x in result.findall("channel")], ["a", "b"])
            self.assertEqual(len(result.findall("programme")), 4)
            self.assertEqual(
                {ET.tostring(x) .strip() for x in result.findall("programme")},
                {ET.tostring(ET.fromstring(x)).strip() for x in (a, b, c, d)})


class PlaylistPruningTests(unittest.TestCase):
    def test_compare_non_us_and_independent_m3u_inventory(self):
        static = [{"name": "DE: Channel "+str(i), "category_id": "9999"} for i in range(120)]
        us = [{"name": "US: Channel "+str(i), "category_id": "58"} for i in range(500)]
        self.assertTrue(inventory_verification(static+us, static, static)["verified"])
        self.assertFalse(inventory_verification(static+us, static, static[:20])["verified"])
        unrelated = [{"name":"DE: Different "+str(i)} for i in range(120)]
        self.assertFalse(inventory_verification(static, static, unrelated)["verified"])

    def test_parse_m3u_names_without_stream_urls(self):
        rows = parse_m3u_inventory([
            '#EXTM3U', '#EXTINF:-1 tvg-id="A.de" tvg-name="A, HD" group-title="DE",DE: A, HD',
            'https://example.invalid/live/user/pass/1.ts',
            '#EXTINF:-1 tvg-id="" group-title="Movies",Movie', 'https://example.invalid/movie/user/pass/2.mp4'])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["name"], "DE: A, HD")
        self.assertEqual(rows[0]["tvg_name"], "A, HD")
        self.assertEqual(rows[0]["epg_channel_id"], "A.de")
        self.assertNotIn("pass", str(rows))

    def test_inventory_and_manual_ids_protected(self):
        channels = {cid: SimpleNamespace(id=cid, names=(name,), norm_names={clean_name(name)})
                    for cid, name in (("zdf.de","ZDF"),("new.gr","New Greek"),
                                      ("manual.de","Manual"),("unused.de","Unused"),
                                      ("alias.de","Alias"),("zdfinfo.de","ZDFinfo"))}
        rows = [{"name":"DE: ZDF HD","epg_channel_id":""},
                {"name":"GR: NEW GREEK FHD","epg_channel_id":""},
                {"name":"Some variant","epg_channel_id":"alias.de"}]
        self.assertEqual(unmatched_guide_ids(channels, rows, {"manual.de"}, False), set())
        self.assertEqual(unmatched_guide_ids(channels, rows, {"manual.de"}, True),
                         {"unused.de","zdfinfo.de"})

    def test_prune_only_requested_ids_and_valid_old_programmes(self):
        import gzip
        from datetime import datetime, timezone
        now = datetime(2026,12,4,12,tzinfo=timezone.utc)
        old = '<programme channel="a" start="20261204100000 +0000" stop="20261204110000 +0000"><title>Old</title></programme>'
        current = old.replace("20261204","20261207").replace("Old","Current")
        malformed = old.replace('stop="20261204110000 +0000"', 'stop="bad"').replace("Old","Unknown")
        unused = current.replace('channel="a"', 'channel="unused"')
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)/"guide.gz"
            doc = '<tv><channel id="a"><display-name>A</display-name></channel><channel id="unused"><display-name>Unused</display-name></channel>'+old*40+current+malformed+unused*40+'</tv>'
            with gzip.open(path,"wb") as out:
                out.write(doc.encode())
            stats = compact_xmltv(path, remove_ids={"unused"}, history_cutoff=now)
            self.assertTrue(stats["applied"])
            self.assertEqual(stats["unmatched_channels_removed"],1)
            self.assertEqual(stats["unmatched_programmes_removed"],40)
            self.assertEqual(stats["programmes_older_than_3_days_removed"],40)
            with gzip.open(path,"rb") as f:
                result=ET.parse(f).getroot()
            self.assertEqual([x.get("id") for x in result.findall("channel")],["a"])
            self.assertEqual({x.findtext("title") for x in result.findall("programme")},{"Current","Unknown"})


if __name__ == "__main__":
    unittest.main()
