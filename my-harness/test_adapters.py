"""结构化抽取单元测试：全部使用内联 HTML，不依赖网络。"""

import unittest

from tools.site_adapters import (
    html_struct,
    jsonld_entities,
    next_data,
    page_meta,
    source_hints,
    tables,
)

HTML_FIXTURE = """<html><head>
<title>测试企业 2025 年年度报告</title>
<meta name="description" content="本报告披露营收与研发投入">
<meta property="article:published_time" content="2026-03-28T09:00:00+08:00">
<meta name="author" content="某公司投资者关系部">
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Organization","name":"测试企业股份有限公司",
 "foundingDate":"2001-05-18","headquarters":"深圳","founder":{"@type":"Person","name":"张某"}}
</script>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Person","name":"李某","jobTitle":"董事长",
 "alumniOf":"清华大学","birthDate":"1970-02-03"}
</script>
</head><body>
<table>
<tr><th>项目</th><th>2025 年</th><th>2024 年</th></tr>
<tr><td>营业收入</td><td>1,234,567</td><td>987,654</td></tr>
<tr><td>研发投入</td><td>89,000</td><td>76,000</td></tr>
</table>
</body></html>"""

NEXT_FIXTURE = """<html><head><title>SPA</title></head><body>
<script id="__NEXT_DATA__" type="application/json">
{"props":{"pageProps":{"product":{"name":"示例产品","releaseDate":"2024-09-01","price":199}}}}
</script></body></html>"""


class PageMetaTests(unittest.TestCase):
    def test_meta_fields_extracted(self):
        facts = page_meta(HTML_FIXTURE)
        joined = " ".join(facts)
        self.assertIn("测试企业", joined)
        self.assertIn("2026-03-28", joined)
        self.assertIn("投资者关系部", joined)

    def test_jsonld_entities_extracted(self):
        entities = jsonld_entities(HTML_FIXTURE)
        joined = " ".join(entities)
        self.assertIn("测试企业股份有限公司", joined)
        self.assertIn("清华大学", joined)

    def test_tables_to_markdown(self):
        grids = tables(HTML_FIXTURE)
        self.assertTrue(grids)
        self.assertIn("营业收入", grids[0])
        self.assertIn("1,234,567", grids[0])
        self.assertIn("---", grids[0])

    def test_next_data_digest(self):
        facts = next_data(NEXT_FIXTURE)
        joined = " ".join(facts)
        self.assertIn("示例产品", joined)

    def test_html_struct_combines_sections(self):
        text = html_struct(HTML_FIXTURE, "https://example.com/report")
        self.assertIn("【页面元信息】", text)
        self.assertIn("【结构化实体】", text)
        self.assertIn("【表格】", text)
        self.assertLessEqual(len(text), 2600)

    def test_empty_html_returns_empty(self):
        self.assertEqual(html_struct(""), "")


class SourceHintTests(unittest.TestCase):
    def test_hints_by_domain(self):
        self.assertIn("官方", source_hints("https://www.gov.cn/a"))
        self.assertIn("百科", source_hints("https://baike.baidu.com/item/x"))
        self.assertIn("学术", source_hints("https://api.openalex.org/works"))
        self.assertIn("社区", source_hints("https://www.zhihu.com/people/x"))
        self.assertIn("标准", source_hints("https://www.rfc-editor.org/rfc/rfc1.txt"))


if __name__ == "__main__":
    unittest.main()
