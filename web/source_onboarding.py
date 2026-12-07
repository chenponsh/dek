"""Reviewer-facing, non-activating source onboarding forms."""
from __future__ import annotations

import hashlib
import hmac
import html
from collections import defaultdict
from urllib.parse import parse_qs, urlsplit

from .review_records import ReviewError
from .source_requests import ISSUE_CODES, SourceRequestStore, normalize_source_url


MAX_FORM_BYTES = 16 * 1024
ISSUE_LABELS = {
    "wrong_title": "标题不对", "incomplete_content": "正文不完整", "wrong_date": "日期不对",
    "irrelevant": "样例无关", "missing": "缺少内容", "pagination": "分页未识别", "other": "其他问题",
}
STATE_LABELS = {
    "created": "等待识别", "preview_ready": "等待确认", "feedback": "正在调整",
    "needs_technical": "需要技术处理", "confirmed": "已确认，等待启用", "cancelled": "已取消",
}
NOTICE_LABELS = {
    "created": "已提交，系统正在识别。",
    "feedback": "反馈已提交，系统将重新识别；无法安全自动调整时会转技术处理。",
    "confirmed": "预览已确认，来源进入待启用队列，尚未上线。",
}


class SourceOnboarding:
    def __init__(self, store: SourceRequestStore, nonces, audit_key: bytes, clock):
        self.store, self.nonces, self.audit_key, self.clock = store, nonces, audit_key, clock

    def check_ready(self) -> None:
        list(self.store.events())

    def _actor(self, user_id: str) -> str:
        return "hmac-sha256:" + hmac.new(self.audit_key, user_id.encode(), hashlib.sha256).hexdigest()

    def _nonce(self, session_id: str, binding: str) -> str:
        return self.nonces.issue(session_id, binding, int(self.clock()) + 900)

    @staticmethod
    def _groups(events) -> list[list[dict]]:
        grouped: dict[str, list[dict]] = defaultdict(list)
        for event in events:
            grouped[event["request_id"]].append(event)
        return sorted(grouped.values(), key=lambda values: values[0]["created_at"], reverse=True)

    @staticmethod
    def _samples(event: dict) -> str:
        rows = "".join(
            "<tr><td>%s</td><td>%s</td><td>%s</td><td>%s</td></tr>" % (
                html.escape(sample.get("question") or sample.get("title") or ""),
                html.escape(sample.get("answer") or ""), html.escape(sample.get("date") or "—"),
                '<a href="%s" target="_blank" rel="noopener noreferrer">原文</a>'
                % html.escape(sample.get("source_url") or "", quote=True),
            ) for sample in event["data"]["samples"]
        )
        return '<div class="table-wrap"><table><thead><tr><th>问题</th><th>答案</th><th>日期</th><th>来源</th></tr></thead><tbody>%s</tbody></table></div>' % rows

    def render(self, session_id: str, notice: str = "") -> bytes:
        cards = []
        for events in self._groups(self.store.events()):
            created, latest = events[0], events[-1]
            request_id = created["request_id"]
            binding = f"source:{request_id}:{latest['event_id']}"
            preview = next((event for event in reversed(events) if event["event"] == "preview_ready"), None)
            body = (
                f'<h2>{html.escape(created["data"]["name"])}</h2>'
                f'<p><a href="{html.escape(created["data"]["url"], quote=True)}" target="_blank" rel="noopener noreferrer">{html.escape(created["data"]["url"])}</a></p>'
                f'<p class="meta">状态：{STATE_LABELS.get(latest["event"], latest["event"])}</p>'
            )
            if preview:
                body += self._samples(preview)
            if latest["event"] == "preview_ready":
                nonce = self._nonce(session_id, binding)
                options = "".join(f'<option value="{code}">{label}</option>' for code, label in ISSUE_LABELS.items())
                body += (
                    '<div class="source-actions">'
                    f'<form method="post" action="/review/source-request"><input type="hidden" name="nonce" value="{nonce}"><input type="hidden" name="binding" value="{html.escape(binding)}"><input type="hidden" name="request_id" value="{request_id}"><input type="hidden" name="preview_event_id" value="{preview["event_id"]}"><button name="action" value="confirm" type="submit">确认预览</button></form>'
                    f'<form method="post" action="/review/source-request"><input type="hidden" name="nonce" value="{nonce}"><input type="hidden" name="binding" value="{html.escape(binding)}"><input type="hidden" name="request_id" value="{request_id}"><label>识别有误 <select name="issue_code">{options}</select></label><input name="comment" maxlength="1000" placeholder="请简单说明问题"><button name="action" value="feedback" type="submit">提交反馈并重新识别</button></form>'
                    '</div>'
                )
            if latest["event"] == "needs_technical":
                body += f'<div class="notice">{html.escape(latest["data"]["reason"])}</div>'
            cards.append('<section class="source-card">' + body + '</section>')
        create_nonce = self._nonce(session_id, "source:new")
        notice_text = NOTICE_LABELS.get(notice, "")
        notice_html = f'<div class="notice">{html.escape(notice_text)}</div>' if notice_text else ""
        page = f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>新增数据来源 · DEK</title><link rel="stylesheet" href="/assets/style.css"><style>.source-shell{{max-width:1180px;margin:auto;padding:24px}}.source-card{{background:#fff;border:1px solid #ddd;border-radius:8px;padding:18px;margin:18px 0}}.source-actions form{{margin:12px 0;display:flex;gap:8px;align-items:center;flex-wrap:wrap}}.source-actions input{{min-width:260px}}</style></head><body><main class="source-shell"><p><a href="/review/">← 返回审核台</a></p><h1>新增数据来源</h1><p class="meta">粘贴公开网页地址后，系统会生成样例供确认。确认只进入待启用队列，不会直接修改或发布知识库。</p>{notice_html}<form method="post" action="/review/source-request" class="source-card"><input type="hidden" name="nonce" value="{create_nonce}"><input type="hidden" name="binding" value="source:new"><label>来源名称（可不填）<input name="name" maxlength="80"></label><label>公开网页地址<input type="url" name="url" required maxlength="2048" placeholder="https://..."></label><button name="action" value="create" type="submit">开始识别</button></form>{''.join(cards) or '<p>暂无申请。</p>'}</main></body></html>'''
        return page.encode("utf-8")

    def submit(self, body: bytes, *, session_id: str, user_id: str) -> tuple[str, str]:
        if len(body) > MAX_FORM_BYTES:
            raise ReviewError("source form too large", "413 Payload Too Large")
        try:
            values = parse_qs(body.decode("utf-8"), keep_blank_values=True, strict_parsing=True, max_num_fields=10)
        except (UnicodeDecodeError, ValueError) as exc:
            raise ReviewError("source form is invalid") from exc
        single = {key: items[0] for key, items in values.items() if len(items) == 1}
        action, nonce, binding = single.get("action", ""), single.get("nonce", ""), single.get("binding", "")
        if len(single) != len(values):
            raise ReviewError("source form is invalid")
        actor = self._actor(user_id)
        if action == "create" and binding == "source:new":
            url = normalize_source_url(single.get("url", ""))
            name = single.get("name", "").strip() or (urlsplit(url).hostname or "新来源")
            if self.nonces.consume(nonce, session_id, binding) is None:
                raise ReviewError("source form nonce is invalid", "409 Conflict")
            event = self.store.create(name, url, actor)
            return event["request_id"], "created"
        request_id = single.get("request_id", "")
        events = list(self.store.events(request_id))
        expected = f"source:{request_id}:{events[-1]['event_id']}" if events else ""
        if binding != expected:
            raise ReviewError("source form is stale", "409 Conflict")
        if action == "feedback":
            issue = single.get("issue_code", "")
            if issue not in ISSUE_CODES:
                raise ReviewError("source feedback is invalid")
            comment = single.get("comment", "").strip()
            if len(comment.encode("utf-8")) > 1000:
                raise ReviewError("source feedback is invalid")
            if self.nonces.consume(nonce, session_id, binding) is None:
                raise ReviewError("source form nonce is invalid", "409 Conflict")
            self.store.add_feedback(request_id, issue, comment, actor)
            return request_id, "feedback"
        if action == "confirm":
            preview_event_id = single.get("preview_event_id", "")
            if not preview_event_id or events[-1]["event"] != "preview_ready" or events[-1]["event_id"] != preview_event_id:
                raise ReviewError("source preview is stale", "409 Conflict")
            if self.nonces.consume(nonce, session_id, binding) is None:
                raise ReviewError("source form nonce is invalid", "409 Conflict")
            self.store.confirm(request_id, preview_event_id, actor)
            return request_id, "confirmed"
        raise ReviewError("source action is invalid")
