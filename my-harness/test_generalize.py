"""通用能力单元测试：题目全部来自题库之外，用来证明"换题也不失效"。"""

import unittest

from core.answer_check import (
    answer_ok,
    evidence_missing_slots,
    extract_answer,
    is_url,
)
from core.question_profile import gap_queries, plan_queries, profile_question


class QuestionProfileTests(unittest.TestCase):
    def test_year_question_yields_year_slot_and_entity(self):
        profile = profile_question("《三体》获得雨果奖是哪一年？")
        self.assertIn("year", profile.slots)
        self.assertEqual(profile.answer_type, "year")
        self.assertTrue(any("三体" in term for term in profile.key_terms))

    def test_person_question_yields_person_slot(self):
        profile = profile_question("现任联合国秘书长是谁？")
        self.assertEqual(profile.answer_type, "person")

    def test_count_question_yields_count_slot(self):
        profile = profile_question("2024 年巴黎奥运会中国代表团获得多少枚金牌？")
        self.assertIn("count", profile.slots)

    def test_money_question_detects_unit_and_report_source(self):
        profile = profile_question("某公司 2025 年年报中研发开支是多少美元？")
        self.assertEqual(profile.answer_type, "money")
        self.assertEqual(profile.unit, "美元")
        self.assertIn("financial_report", profile.sources)

    def test_snapshot_date_is_parsed(self):
        profile = profile_question("截至 2026 年 3 月 1 日，某平台共有多少注册用户？")
        self.assertEqual(profile.snapshot, "2026-03-01")
        self.assertTrue(profile.fresh)

    def test_attachment_marks_multi_step(self):
        profile = profile_question("按图找到编号\n![附件 1](http://x/y.png)")
        self.assertTrue(profile.has_attachment)
        self.assertTrue(profile.multi_step)

    def test_plan_queries_uses_entity_and_slot_word(self):
        profile = profile_question("爱因斯坦获得诺贝尔物理学奖是哪一年？")
        queries = plan_queries(profile, 3)
        self.assertTrue(queries)
        self.assertTrue(any("爱因斯坦" in query for query in queries))
        self.assertTrue(all("数量 统计" not in query and "日期" not in query for query in queries))


class AnswerCheckTests(unittest.TestCase):
    def setUp(self):
        self.profile = profile_question("某标准规定的时间符号是哪一年发布的？")

    def test_url_only_answer_is_rejected(self):
        self.assertTrue(is_url("https://baike.baidu.com/item/x"))
        ok, _ = answer_ok("https://baike.baidu.com/item/x", self.profile)
        self.assertFalse(ok)

    def test_refusal_is_rejected(self):
        ok, _ = answer_ok("无法确定", self.profile)
        self.assertFalse(ok)

    def test_valid_year_answer_passes(self):
        ok, missing = answer_ok("该标准于 2019 年发布。", self.profile)
        self.assertTrue(ok)
        self.assertEqual(missing, [])

    def test_missing_slots_detected_from_evidence(self):
        missing = evidence_missing_slots("这是一段没有年份的说明文字。", self.profile)
        self.assertIn("year", missing)
        ok_evidence = "该标准由 ISO 于 2019 年发布。"
        self.assertNotIn("year", evidence_missing_slots(ok_evidence, self.profile))

    def test_extract_answer_prefers_sentence_with_value(self):
        evidence = (
            "搜索结果：\n"
            "- 某标准简介\n"
            "  https://example.com/a\n"
            "  该页面介绍标准的背景。\n"
            "官方财报原文：\n"
            "  该标准由国际标准化组织于 2019 年正式发布，编号 ISO 8601。\n"
        )
        answer = extract_answer(self.profile, evidence)
        self.assertIn("2019", answer)
        self.assertFalse(is_url(answer))

    def test_gap_queries_include_slot_word(self):
        queries = gap_queries(self.profile, ["year"], 2)
        self.assertTrue(queries)
        self.assertTrue(any("年份" in query for query in queries))


if __name__ == "__main__":
    unittest.main()


class FinalizeAnswerTests(unittest.TestCase):
    """端到端兜底：模型只给出链接时，必须换成证据里的可核实答案。"""

    def test_url_answer_is_replaced_by_evidence(self):
        from core.agent_loop import AgentLoop

        profile = profile_question("某标准是哪一年发布的？")
        evidence = "官方财报原文：\n  该标准由国际标准化组织于 2019 年正式发布。"
        out = AgentLoop._finalize_answer(
            None, "https://example.com/a", profile, evidence
        )
        self.assertNotIn("http", out)
        self.assertIn("2019", out)

    def test_fallback_answer_never_returns_bare_url(self):
        from core.agent_loop import AgentLoop

        evidence = "搜索结果：\n- 条目\n  https://example.com/x\n"
        out = AgentLoop._fallback_answer("这是什么东西？", evidence)
        self.assertNotIn("http", out)


class ValueCandidateTests(unittest.TestCase):
    """证据内候选值应按"出现次数 × 来源权威度"排序。"""

    def test_authoritative_value_ranks_first(self):
        from core.answer_check import value_candidates
        from core.question_profile import profile_question

        evidence = (
            "搜索结果：\n  该标准于 2018 年发布。\n"
            "网页正文：\n  该标准由 ISO 于 2019 年发布。\n"
            "官方财报原文：\n  该标准于 2019 年正式发布。\n"
        )
        profile = profile_question("某标准是哪一年发布的？")
        ranked = value_candidates(profile, evidence)
        self.assertTrue(ranked)
        self.assertIn("2019", ranked[0])

class EvidenceRankingTests(unittest.TestCase):
    """通用证据排序：槽位值加权、来源偏好、冲突提示。"""

    def test_excerpt_prefers_slot_value_window(self):
        from core.agent_loop import AgentLoop
        from core.question_profile import profile_question

        filler = "无关介绍文字。" * 200
        answer = "本期业绩公告显示，研发开支为 2,400 千美元，同比增加。"
        text = filler + answer + filler
        profile = profile_question("本期研发开支是多少美元？")
        excerpt = AgentLoop._relevant_excerpt(
            text, "研发开支 金额", 600, profile=profile
        )
        self.assertIn("2,400", excerpt)

    def test_result_urls_follow_source_preference(self):
        from core.agent_loop import AgentLoop
        from core.question_profile import profile_question

        urls = (
            "https://www.sohu.com/a/123.html "
            "https://www.gov.cn/zhengce/2026-01/01/content_1.htm "
            "https://baike.baidu.com/item/xyz"
        )
        profile = profile_question("某政策的官方公告是哪一年发布的")
        ranked = AgentLoop._result_urls(
            [urls], limit=3, query="某政策的官方公告是哪一年发布的", profile=profile
        )
        self.assertIn("gov.cn", ranked[0])

    def test_conflict_note_only_when_requested(self):
        from core.answer_check import value_candidates
        from core.question_profile import profile_question

        evidence = (
            "搜索结果：\n  该标准于 2018 年发布。\n"
            "网页正文：\n  该标准于 2019 年发布。\n"
        )
        profile = profile_question("某标准是哪一年发布的？")
        plain = value_candidates(profile, evidence)
        noted = value_candidates(profile, evidence, with_conflict=True)
        self.assertTrue(all("注意" not in line for line in plain))
        self.assertTrue(any("矛盾" in line for line in noted))

