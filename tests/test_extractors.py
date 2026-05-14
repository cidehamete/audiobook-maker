import unittest

from extractors import Chapter, _is_title_only_section, _merge_title_only_sections


class EpubSectionMergeTests(unittest.TestCase):
    def test_detects_title_only_body_section(self):
        chapter = Chapter(
            index=1,
            title="One",
            text="ONE",
            section_type="body",
            source_spine_index=6,
            source_href="OEBPS/xhtml/chapter1_split_000.xhtml",
        )

        self.assertTrue(_is_title_only_section(chapter))

    def test_does_not_treat_tiny_sentence_as_title_only(self):
        chapter = Chapter(index=1, title="Chapter 1", text="He left.", section_type="body")

        self.assertFalse(_is_title_only_section(chapter))

    def test_merges_title_only_section_into_following_body_chapter(self):
        chapters = [
            Chapter(
                index=1,
                title="One",
                text="ONE",
                section_type="body",
                source_spine_index=6,
                source_href="OEBPS/xhtml/chapter1_split_000.xhtml",
                source_spine_indexes=[6],
                source_hrefs=["OEBPS/xhtml/chapter1_split_000.xhtml"],
            ),
            Chapter(
                index=2,
                title="Chapter 2",
                text="Dear Babichev,\n\nWhat was it you called the static?",
                section_type="body",
                source_spine_index=7,
                source_href="OEBPS/xhtml/chapter1_split_001.xhtml",
                source_spine_indexes=[7],
                source_hrefs=["OEBPS/xhtml/chapter1_split_001.xhtml"],
            ),
        ]

        merged = _merge_title_only_sections(chapters)

        self.assertEqual(len(merged), 1)
        self.assertEqual(merged[0].index, 1)
        self.assertEqual(merged[0].title, "One")
        self.assertTrue(merged[0].text.startswith("ONE\n\nDear Babichev"))
        self.assertEqual(merged[0].source_spine_index, 7)
        self.assertEqual(merged[0].source_spine_indexes, [6, 7])
        self.assertEqual(
            merged[0].source_hrefs,
            [
                "OEBPS/xhtml/chapter1_split_000.xhtml",
                "OEBPS/xhtml/chapter1_split_001.xhtml",
            ],
        )

    def test_does_not_merge_title_only_section_into_frontmatter(self):
        chapters = [
            Chapter(index=1, title="One", text="ONE", section_type="body"),
            Chapter(index=2, title="Copyright", text="All rights reserved.", section_type="copyright"),
        ]

        merged = _merge_title_only_sections(chapters)

        self.assertEqual(len(merged), 2)
        self.assertEqual([chapter.index for chapter in merged], [1, 2])


if __name__ == "__main__":
    unittest.main()
