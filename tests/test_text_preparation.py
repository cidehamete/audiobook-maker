import unittest

from generator import _prepare_display_text, _prepare_tts_text


class TextPreparationTests(unittest.TestCase):
    def test_tts_text_removes_dialogue_quotes_but_keeps_apostrophes(self):
        source = '“Don’t,” Eason said. ‘I’m keeping Douglas’s cello.’'

        self.assertEqual(
            _prepare_tts_text(source),
            "Don't, Eason said. I'm keeping Douglas's cello.",
        )

    def test_display_text_preserves_book_punctuation(self):
        source = '“Don’t,” Eason said. ‘I’m keeping Douglas’s cello.’'

        self.assertEqual(_prepare_display_text(source), source)

    def test_tts_text_turns_dashes_and_ellipses_into_stable_pacing(self):
        source = "Wait—listen… then go."

        self.assertEqual(_prepare_tts_text(source), "Wait; listen. then go.")

    def test_tts_text_removes_standalone_straight_quotes(self):
        source = "'Hello,' she said. It's fine."

        self.assertEqual(_prepare_tts_text(source), "Hello, she said. It's fine.")


if __name__ == "__main__":
    unittest.main()
