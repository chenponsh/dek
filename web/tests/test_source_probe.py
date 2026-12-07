import socket
import unittest

from web.source_probe import FetchedPage, SafeSourceClient, analyze_source
from web.source_requests import SourceRequestError


LISTING = """<html><body>
<ul>
<![CDATA[<li><a href="/a/1.html">如何办理药品补充申请？</a><span>2026-12-01</span></li>]]>
<li><a href="/a/2.html">药品再注册需要哪些资料？</a><span>2026-12-02</span></li>
</ul>
</body></html>"""


class FakeClient:
    def __init__(self):
        self.pages = {
            "https://example.com/list": LISTING,
            "https://example.com/a/1.html": "<html><title>办理补充申请</title><body><h1>如何办理药品补充申请？</h1><!--ZJEG_RSS.content.begin--><p>申请人应提交完整资料，并按要求补充相关证明。</p><p>发布日期 2026年12月1日</p><!--ZJEG_RSS.content.end--></body></html>",
            "https://example.com/a/2.html": "<html><body><h1>药品再注册需要哪些资料？</h1><article><p>需要提交申请表和相关证明文件，并确保全部申报资料真实、准确、完整且可追溯。</p></article></body></html>",
        }

    def fetch(self, url):
        return FetchedPage(url, self.pages[url])


class SourceProbeTests(unittest.TestCase):
    def test_common_list_and_detail_pages_produce_reviewable_samples(self):
        samples = analyze_source("https://example.com/list", client=FakeClient(), sample_limit=2)
        self.assertEqual(len(samples), 2)
        by_question = {sample["question"]: sample for sample in samples}
        self.assertIn("证明文件", by_question["药品再注册需要哪些资料？"]["answer"])
        self.assertEqual(by_question["如何办理药品补充申请？"]["date"], "2026-12-01")

    def test_resolver_rejects_any_private_destination(self):
        def private(*_args, **_kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with self.assertRaisesRegex(SourceRequestError, "private"):
            SafeSourceClient(resolver=private).fetch("https://example.com/")

    def test_cross_host_links_are_not_probed(self):
        client = FakeClient()
        client.pages["https://example.com/list"] = '<a href="https://evil.example/a">一个外部问题链接？</a> 2026-12-01'
        with self.assertRaisesRegex(SourceRequestError, "no reviewable"):
            analyze_source("https://example.com/list", client=client)

    def test_navigation_only_detail_is_refused_instead_of_previewed(self):
        client = FakeClient()
        client.pages["https://example.com/list"] = '<a href="/navigation">一个看似相关的导航链接？</a>'
        client.pages["https://example.com/navigation"] = '<html><h1>导航</h1><nav>首页 栏目 联系我们</nav></html>'
        with self.assertRaisesRegex(SourceRequestError, "no reviewable"):
            analyze_source("https://example.com/list", client=client)


if __name__ == "__main__":
    unittest.main()
