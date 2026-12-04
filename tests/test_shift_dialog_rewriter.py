from __future__ import annotations

import unittest

from factory_sop_rag.shift_dialog_rewriter import (
    DialogTurn,
    ShiftDialogRewriterService,
)


class TestShiftDialogRewriter(unittest.TestCase):
    def setUp(self) -> None:
        self.service = ShiftDialogRewriterService()

    def test_trap_45_nfkc_emoji_combining_offset_exact(self) -> None:
        """TRAP-45: Preserve exact [start, end) character spans across NFKC, fullwidth, combining marks, and Emoji."""
        raw_text = "夜班⚠️接班Cafe\u0301检查：ＷＢ０２机台（温度１８５℃）报ＮＳＯＰ虚焊🔧，核对ＳＯＰ－ＷＢ－２０４！"
        _, tokens = self.service.tokenize_with_offsets(raw_text)
        self.assertGreater(len(tokens), 5)
        for token in tokens:
            self.assertEqual(
                raw_text[token.start : token.end],
                token.surface_text,
                f"Token offset drift for {token}",
            )

        _, spans = self.service.extract_entities(raw_text)
        self.assertGreaterEqual(len(spans), 3)
        for span in spans:
            self.assertEqual(
                raw_text[span.start : span.end],
                span.surface_text,
                f"Entity offset drift for {span}",
            )
        line_spans = [item for item in spans if item.entity_type == "FAB_LINE"]
        self.assertEqual(len(line_spans), 1)
        self.assertEqual(line_spans[0].canonical_value, "LINE-WB02")
        self.assertEqual(raw_text[line_spans[0].start : line_spans[0].end], "ＷＢ０２")

        doc_spans = [item for item in spans if item.entity_type == "SOP_DOC"]
        self.assertEqual(len(doc_spans), 1)
        self.assertEqual(doc_spans[0].canonical_value, "SOP-WB-204")
        self.assertEqual(raw_text[doc_spans[0].start : doc_spans[0].end], "ＳＯＰ－ＷＢ－２０４")

    def test_multiturn_coreference_resolution_backfills_entities(self) -> None:
        history = [
            DialogTurn(
                role="user",
                text="刚才WB02机台金丝球焊报NSOP虚焊，参考SOP-WB-204。",
            ),
            DialogTurn(
                role="assistant",
                text="已记录LINE-WB02与SOP-WB-204。",
            ),
        ]
        rewritten = self.service.rewrite(
            current_utterance="那它最新的超声功率上限是多少？",
            history=history,
        )
        self.assertIn("WB", rewritten.inferred_stations)
        self.assertIn("LINE-WB02", rewritten.inferred_fab_lines)
        self.assertIn("SOP-WB-204", rewritten.inferred_doc_ids)
        self.assertIn("NSOP", rewritten.inferred_faults)
        self.assertGreaterEqual(len(rewritten.resolved_coreferences), 2)
        self.assertIn("SOP-WB-204", rewritten.rewritten_query)

    def test_domain_synonym_expansion_bilingual(self) -> None:
        rewritten = self.service.rewrite("回流焊焊球空洞void异常怎么处理？")
        self.assertIn("RF", rewritten.inferred_stations)
        self.assertIn("VOID", rewritten.inferred_faults)
        self.assertIn("峰值温度", rewritten.expanded_terms)
        self.assertIn("气孔", rewritten.expanded_terms)

    def test_fallback_fab_line_applied_when_missing(self) -> None:
        rewritten = self.service.rewrite(
            current_utterance="当前氮气含氧量上限是多少？",
            fallback_fab_line="LINE-RF05",
        )
        self.assertEqual(rewritten.inferred_fab_lines, ("LINE-RF05",))

    def test_combining_diacritic_and_degree_symbol_expansion(self) -> None:
        raw_text = "re\u0301flow温度243℃检查RF05"
        proj, tokens = self.service.tokenize_with_offsets(raw_text)
        self.assertIn("243°C", proj.normalized_text)
        rf_tokens = [item for item in tokens if item.normalized_token == "rf05"]
        self.assertEqual(len(rf_tokens), 1)
        self.assertEqual(raw_text[rf_tokens[0].start : rf_tokens[0].end], "RF05")

    def test_query_fingerprint_is_deterministic_and_sensitive(self) -> None:
        first = self.service.rewrite("WB02超声功率上限")
        second = self.service.rewrite("ＷＢ０２超声功率上限")
        third = self.service.rewrite("RF05回流焊峰值温度")
        self.assertEqual(first.query_fingerprint, second.query_fingerprint)
        self.assertNotEqual(first.query_fingerprint, third.query_fingerprint)


if __name__ == "__main__":
    unittest.main()
