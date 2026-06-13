import unittest

from generator import _apply_playback_sequence, _build_source_candidates, _build_source_lookup
from uploader import IMMUTABLE_CACHE_CONTROL, MANIFEST_CACHE_CONTROL, _get_cache_control


class ManifestOptimizationTests(unittest.TestCase):
    def test_source_lookup_indexes_all_reader_matching_keys(self):
        chapters = [
            {
                "index": 1,
                "source_spine_index": 7,
                "source_href": "OEBPS/xhtml/chapter1_split_001.xhtml#page",
                "source_item_id": "item-chapter-1",
                "source_spine_indexes": [6, 7],
                "source_hrefs": [
                    "OEBPS/xhtml/chapter1_split_000.xhtml",
                    "OEBPS/xhtml/chapter1_split_001.xhtml#page",
                ],
            },
            {
                "index": 2,
                "source_spine_index": 8,
                "source_href": "OEBPS/xhtml/chapter2.xhtml",
                "source_item_id": "item-chapter-2",
            },
        ]

        lookup = _build_source_lookup(chapters)

        self.assertEqual(lookup["by_spine_index"]["6"], [1])
        self.assertEqual(lookup["by_spine_index"]["7"], [1])
        self.assertEqual(lookup["by_spine_index"]["8"], [2])
        self.assertEqual(lookup["by_item_id"]["item-chapter-1"], [1])
        self.assertEqual(lookup["by_href"]["OEBPS/xhtml/chapter1_split_001.xhtml#page"], [1])
        self.assertEqual(lookup["by_href"]["OEBPS/xhtml/chapter1_split_001.xhtml"], [1])
        self.assertEqual(lookup["by_href"]["chapter1_split_001.xhtml"], [1])

    def test_source_lookup_preserves_split_chapter_candidates(self):
        chapters = [
            {
                "index": 1,
                "source_spine_index": 4,
                "source_href": "chapter.xhtml",
                "source_item_id": "chapter",
            },
            {
                "index": 2,
                "source_spine_index": 4,
                "source_href": "chapter.xhtml",
                "source_item_id": "chapter",
            },
        ]

        lookup = _build_source_lookup(chapters)

        self.assertEqual(lookup["by_spine_index"]["4"], [1, 2])
        self.assertEqual(lookup["by_href"]["chapter.xhtml"], [1, 2])
        self.assertEqual(lookup["by_item_id"]["chapter"], [1, 2])

    def test_source_candidates_include_chunk_order_for_split_chapters(self):
        chapters = [
            {
                "index": 1,
                "manifest_position": 0,
                "source_spine_index": 4,
                "source_href": "chapter.xhtml",
                "source_item_id": "chapter",
                "chunk_index_in_source": 1,
                "chunks_in_source": 2,
                "section_type": "body",
            },
            {
                "index": 2,
                "manifest_position": 1,
                "source_spine_index": 4,
                "source_href": "chapter.xhtml",
                "source_item_id": "chapter",
                "chunk_index_in_source": 2,
                "chunks_in_source": 2,
                "section_type": "body",
            },
        ]

        candidates = _build_source_candidates(chapters)

        self.assertEqual(
            candidates["by_href"]["chapter.xhtml"],
            [
                {
                    "chapter_index": 1,
                    "manifest_position": 0,
                    "chunk_index_in_source": 1,
                    "chunks_in_source": 2,
                    "section_type": "body",
                    "is_primary_source": True,
                },
                {
                    "chapter_index": 2,
                    "manifest_position": 1,
                    "chunk_index_in_source": 2,
                    "chunks_in_source": 2,
                    "section_type": "body",
                    "is_primary_source": True,
                },
            ],
        )

    def test_playback_sequence_adds_neighbors_without_section_rematching(self):
        chapters = [
            {"index": 1, "audio_url": "chapter_01.mp3", "word_count": 10},
            {"index": 2, "audio_url": "", "word_count": 0},
            {"index": 3, "audio_url": "chapter_03.mp3", "word_count": 12},
        ]

        sequence = _apply_playback_sequence(chapters)

        self.assertEqual(sequence, [1, 3])
        self.assertEqual(chapters[0]["playback_position"], 0)
        self.assertIsNone(chapters[0]["previous_playable_chapter_index"])
        self.assertEqual(chapters[0]["next_playable_chapter_index"], 3)
        self.assertFalse(chapters[1]["is_playable"])
        self.assertEqual(chapters[2]["previous_playable_chapter_index"], 1)
        self.assertIsNone(chapters[2]["next_playable_chapter_index"])

    def test_upload_cache_control_uses_versioned_asset_defaults(self):
        self.assertEqual(_get_cache_control("manifest.json"), MANIFEST_CACHE_CONTROL)
        self.assertEqual(_get_cache_control("audio/chapter_01.mp3"), IMMUTABLE_CACHE_CONTROL)
        self.assertEqual(
            _get_cache_control("timestamps/chapter_01_timestamps.json"),
            IMMUTABLE_CACHE_CONTROL,
        )


if __name__ == "__main__":
    unittest.main()
