"""A channel takes its shows from the first guide that has any for it.
Run:  python tests/test_epg_merge.py
"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import epg  # noqa: E402


def guide(path, channels, programmes):
    body = "".join(f'<channel id="{c}"><display-name>{c}</display-name></channel>' for c in channels)
    body += "".join(f'<programme start="20261112120000 +0000" stop="20261112130000 +0000" channel="{c}"><title>{t}</title></programme>'
                    for c, t in programmes)
    with open(path, "w", encoding="utf-8") as f:
        f.write(f'<?xml version="1.0"?><tv>{body}</tv>')


class Merge(unittest.TestCase):
    def merge(self, wanted, a, b, fill=None):
        d = tempfile.mkdtemp()
        pa, pb, out = os.path.join(d, "a.xml"), os.path.join(d, "b.xml"), os.path.join(d, "m.xml")
        guide(pa, *a)
        guide(pb, *b)
        # sources are (label, url); a local file path is its own copy
        stats = epg.merge_xmltv([("A", pa), ("B", pb)], wanted, out, "ua", gz=False, fill=fill)
        return stats, open(out, encoding="utf-8").read()

    def test_a_channel_listed_by_one_guide_but_with_shows_in_the_next_gets_the_shows(self):
        # A lists x and y but only has shows for y; B has the shows for x.
        stats, text = self.merge({"x", "y"}, (["x", "y"], [("y", "Y from A")]), (["x"], [("x", "X from B")]))
        self.assertIn("X from B", text)
        self.assertIn("Y from A", text)
        self.assertEqual(stats["channels"], 2)
        self.assertEqual(stats["programs"], 2)

    def test_the_first_guide_wins_when_both_have_shows(self):
        _, text = self.merge({"x"}, (["x"], [("x", "From A")]), (["x"], [("x", "From B")]))
        self.assertIn("From A", text)
        self.assertNotIn("From B", text)

    def test_placeholders_for_a_listed_channel_with_no_shows_anywhere(self):
        stats, text = self.merge({"x", "z"}, (["x", "z"], [("x", "X")]), (["x"], []), fill={"x": "Chan X", "z": "Chan Z"})
        self.assertIn("No guide data", text)
        self.assertEqual(stats["placeholders"], 1)


def named_guide(path, chans, programmes):
    """chans: {id: display name}"""
    body = "".join(f'<channel id="{c}"><display-name>{n}</display-name></channel>' for c, n in chans.items())
    body += "".join(f'<programme start="20261112120000 +0000" stop="20261112130000 +0000" channel="{c}"><title>{t}</title></programme>'
                    for c, t in programmes)
    with open(path, "w", encoding="utf-8") as f:
        f.write(f'<?xml version="1.0"?><tv>{body}</tv>')


class NameBridge(unittest.TestCase):
    def run_merge(self, chans, programmes, wanted, names, fill=None):
        d = tempfile.mkdtemp()
        p, out = os.path.join(d, "a.xml"), os.path.join(d, "m.xml")
        named_guide(p, chans, programmes)
        stats = epg.merge_xmltv([("A", p)], wanted, out, "ua", gz=False, fill=fill, names=names)
        return stats, open(out, encoding="utf-8").read(), d

    def test_a_channel_with_no_id_in_the_guide_gets_the_shows_of_the_same_named_channel(self):
        stats, text, d = self.run_merge({"ESPN.us": "ESPN HD"}, [("ESPN.us", "Game Night")],
                                        {"nothing.us"}, {"dummy-7": "US| ESPN FHD"}, fill={"dummy-7": "US| ESPN FHD"})
        self.assertIn('channel="dummy-7"', text)
        self.assertIn("Game Night", text)
        self.assertNotIn("No guide data", text)
        self.assertEqual(stats["bridged"], 1)
        self.assertEqual([f for f in os.listdir(d) if f.endswith(".spool")], [])      # no temporary file left

    def test_a_listed_channel_with_no_shows_is_filled_from_its_namesake(self):
        stats, text, _ = self.run_merge({"cnn.us": "CNN", "CNN.alt": "CNN"}, [("CNN.alt", "News Hour")],
                                        {"cnn.us"}, {"cnn.us": "CNN"})
        self.assertIn('channel="cnn.us"', text)
        self.assertIn("News Hour", text)
        self.assertEqual(stats["bridged"], 1)

    def test_a_real_id_match_beats_a_name_match(self):
        _, text, _ = self.run_merge({"a.us": "Alpha", "b.us": "Alpha"}, [("b.us", "Wrong"), ("a.us", "Right")],
                                    {"a.us"}, {"a.us": "Alpha"})
        self.assertIn("Right", text)
        self.assertNotIn("Wrong", text)

    def test_the_same_country_is_preferred_and_short_or_unknown_names_are_left_alone(self):
        chans = {"Sky.de": "Sky News", "Sky.uk": "Sky News"}
        _, text, _ = self.run_merge(chans, [("Sky.de", "German"), ("Sky.uk", "British")],
                                    {"x"}, {"dummy-1": "UK| Sky News HD"})
        self.assertIn("British", text)
        self.assertNotIn("German", text)
        stats, _, _ = self.run_merge({"ab": "AB"}, [("ab", "Tiny")], {"x"}, {"dummy-2": "AB", "dummy-3": "No such channel"})
        self.assertEqual(stats["bridged"], 0)

    def test_a_channel_nothing_matches_still_gets_its_placeholder(self):
        stats, text, _ = self.run_merge({"q.us": "Q"}, [], {"nothing"}, {"dummy-9": "Unknown Channel"},
                                        fill={"dummy-9": "Unknown Channel"})
        self.assertIn("No guide data", text)
        self.assertEqual(stats["placeholders"], 1)


if __name__ == "__main__":
    unittest.main()
