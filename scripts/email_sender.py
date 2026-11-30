#!/usr/bin/env python3
"""
Email Sender

smtplib를 사용하여 이메일을 발송하는 도구.
환경 변수로 SMTP 설정을 받음.

앱 비밀번호 생성 방법 (Gmail 기준): 
- https://myaccount.google.com/security 접속 → 2단계 인증 활성화 (이미 돼 있으면 skip)
- https://myaccount.google.com/apppasswords 접속
- 앱 이름 입력 (예: OSS SMTP) → 만들기 클릭
- 생성된 16자리 코드 (공백 제거)를 SMTP_PASSWORD로 사용
"""

import sys
import json
import os
import re
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.utils import formataddr
from typing import Optional
from pathlib import Path
try:
    from dotenv import load_dotenv
except ModuleNotFoundError:
    def load_dotenv(path: Path) -> None:
        """Load simple KEY=VALUE pairs, including quoted multiline values."""
        pending_key = None
        pending_lines: list[str] = []

        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if pending_key:
                if line.endswith('"'):
                    pending_lines.append(line[:-1])
                    os.environ.setdefault(pending_key, "\n".join(pending_lines))
                    pending_key = None
                    pending_lines = []
                else:
                    pending_lines.append(raw_line)
                continue

            if not line or line.startswith("#") or "=" not in line:
                continue

            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if value.startswith('"') and not (len(value) > 1 and value.endswith('"')):
                pending_key = key
                pending_lines = [value[1:]]
            else:
                os.environ.setdefault(key, value.strip('"'))

env_path = Path(__file__).resolve().parents[1] / ".env"  # 저장소 루트의 .env
load_dotenv(env_path)


def recipients_env(subject: Optional[str] = None) -> str:
    """주제별 수신자 환경 변수 이름. ai -> RECIPIENTS_AI, semi-conductor -> RECIPIENTS_SEMI_CONDUCTOR."""
    if not subject:
        return "RECIPIENTS"
    return "RECIPIENTS_" + re.sub(r"[^0-9A-Za-z]+", "_", subject).upper()


def get_recipients(subject: Optional[str] = None) -> list[str]:
    """수신자 목록을 파싱하여 반환.

    RECIPIENTS 는 항상 포함하고, 주제가 주어지면 주제별 변수(RECIPIENTS_<주제>)를 덧붙임.
    중복 주소(대소문자 무시)는 처음 나온 것 하나만 남김.
    쉼표(,) 또는 줄바꿈(\\n) 구분자를 모두 지원:
      RECIPIENTS=a@b.com,c@d.com
      RECIPIENTS_AI="a@b.com
      c@d.com"
    """
    names = ["RECIPIENTS"]
    if subject:
        names.append(recipients_env(subject))

    recipients: list[str] = []
    seen: set[str] = set()
    for name in names:
        for r in re.split(r"[,\n]", os.getenv(name, "")):
            r = r.strip()
            if r and r.lower() not in seen:
                seen.add(r.lower())
                recipients.append(r)
    return recipients


_VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


def _parse_rules(css: str) -> list:
    """단순 선택자(태그, .클래스, 자손 결합)만 골라 (우선순위, 선택자 조각, 선언) 목록으로 만듦.
    :hover 같은 의사 선택자와 복잡한 선택자는 제외."""
    rules = []
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    for order, m in enumerate(re.finditer(r"([^{}]+)\{([^{}]*)\}", css)):
        decl = m.group(2).strip().rstrip(";")
        for sel in m.group(1).split(","):
            sel = sel.strip()
            if not sel or re.search(r"[:\[>+~#*@]", sel):
                continue
            parts = []
            for tok in sel.split():
                mt = re.fullmatch(r"([A-Za-z][A-Za-z0-9]*)?((?:\.[\w-]+)*)", tok)
                if not mt:
                    parts = []
                    break
                parts.append((mt.group(1) or "", mt.group(2)))
            if parts:
                spec = sum(len([c for c in cl.split(".") if c]) for _, cl in parts) * 10 + sum(1 for t, _ in parts if t)
                rules.append(((spec, order), parts, decl))
    return sorted(rules, key=lambda r: r[0])


def _matches(parts, stack) -> bool:
    """stack: [(tag, {classes}), ...] 마지막이 현재 요소. 자손 결합 선택자를 매칭."""
    def one(part, el):
        tag, cls = part
        classes = {c for c in cls.split(".") if c}
        return (not tag or tag == el[0]) and classes <= el[1]

    if not one(parts[-1], stack[-1]):
        return False
    i = len(stack) - 2
    for part in reversed(parts[:-1]):
        while i >= 0 and not one(part, stack[i]):
            i -= 1
        if i < 0:
            return False
        i -= 1
    return True


def inline_css(html: str) -> str:
    """<style> 규칙을 각 요소의 style 속성으로 옮김 (표준 라이브러리만 사용).

    네이버메일 등 일부 웹메일은 <head>의 <style>을 무시해 스타일이 사라지므로 발송 직전에 인라인화함.
    <style> 블록은 그대로 두므로 지원하는 클라이언트에서는 이전과 동일하게 보임.
    실패하면 원본 HTML 을 그대로 사용(발송은 계속).
    """
    from html import escape
    from html.parser import HTMLParser

    try:
        css = "\n".join(re.findall(r"<style[^>]*>(.*?)</style>", html, flags=re.S | re.I))
        rules = _parse_rules(css)
        if not rules:
            return html

        class Inliner(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=False)
                self.out = []
                self.stack = []
                self.in_head = False

            def _tag(self, tag, attrs, closing=""):
                classes = set((dict(attrs).get("class") or "").split())
                stack = self.stack + [(tag, classes)]
                decls = [d for _, parts, d in rules if _matches(parts, stack)]
                if decls and not self.in_head:
                    # 규칙 선언 뒤에 기존 인라인 style 을 붙여 인라인 값이 우선하게 함
                    existing = dict(attrs).get("style")
                    attrs = [(k, v) for k, v in attrs if k != "style"]
                    style = ";".join(decls)
                    # 그라데이션을 못 읽는 클라이언트용 대체 배경색(첫 색)을 앞에 둠
                    style = re.sub(r"background:(linear-gradient\([^,]+,\s*(#[0-9a-fA-F]{3,8}))", r"background-color:\2;background:\1", style)
                    if existing:
                        style += ";" + existing.strip().rstrip(";")
                    attrs.append(("style", style))
                items = [tag] + [k if v is None else f'{k}="{escape(v, quote=True)}"' for k, v in attrs]
                return "<" + " ".join(items) + closing + ">"

            def handle_starttag(self, tag, attrs):
                if tag == "head":
                    self.in_head = True
                self.out.append(self._tag(tag, attrs))
                if tag not in _VOID_TAGS:
                    self.stack.append((tag, set((dict(attrs).get("class") or "").split())))

            def handle_startendtag(self, tag, attrs):
                self.out.append(self._tag(tag, attrs, " /"))

            def handle_endtag(self, tag):
                self.out.append(f"</{tag}>")
                if tag == "head":
                    self.in_head = False
                for i in range(len(self.stack) - 1, -1, -1):
                    if self.stack[i][0] == tag:
                        del self.stack[i:]
                        break

            def handle_data(self, data):
                self.out.append(data)

            def handle_entityref(self, name):
                self.out.append(f"&{name};")

            def handle_charref(self, name):
                self.out.append(f"&#{name};")

            def handle_comment(self, data):
                self.out.append(f"<!--{data}-->")

            def handle_decl(self, decl):
                self.out.append(f"<!{decl}>")

        parser = Inliner()
        parser.feed(html)
        parser.close()
        return "".join(parser.out)
    except Exception as e:
        print(f"Warning: CSS 인라인화 건너뜀 ({e})", file=sys.stderr)
        return html


def send_email(
    to: str,
    subject: str,
    body_text: str,
    body_html: Optional[str] = None,
    smtp_server: Optional[str] = None,
    smtp_port: Optional[int] = None,
    smtp_user: Optional[str] = None,
    smtp_password: Optional[str] = None,
    sender_name: Optional[str] = None
) -> bool:
    """
    이메일 발송

    Args:
        to: 수신자 이메일
        subject: 제목
        body_text: 본문 (텍스트)
        body_html: 본문 (HTML, 선택)
        smtp_server: SMTP 서버 (환경 변수 SMTP_SERVER 또는 인자)
        smtp_port: SMTP 포트 (환경 변수 SMTP_PORT 또는 인자, 기본: 587)
        smtp_user: SMTP 사용자 (환경 변수 SMTP_USER 또는 인자)
        smtp_password: SMTP 비밀번호 (환경 변수 SMTP_PASSWORD 또는 인자)
        sender_name: 보낸사람 표시 이름 (선택, 예: "AI 뉴스레터")

    Returns:
        성공 여부
    """
    smtp_server = smtp_server or os.getenv("SMTP_SERVER")
    smtp_port = smtp_port or int(os.getenv("SMTP_PORT", "587"))
    smtp_user = smtp_user or os.getenv("SMTP_USER")
    smtp_password = smtp_password or os.getenv("SMTP_PASSWORD")

    if not all([smtp_server, smtp_user, smtp_password]):
        print("Error: SMTP configuration missing. Set SMTP_SERVER, SMTP_USER, SMTP_PASSWORD environment variables.", file=sys.stderr)
        return False

    try:
        msg = MIMEMultipart('alternative')
        msg['Subject'] = subject
        msg['From'] = formataddr((sender_name, smtp_user)) if sender_name else smtp_user
        msg['To'] = to

        part1 = MIMEText(body_text, 'plain')
        msg.attach(part1)

        if body_html:
            part2 = MIMEText(inline_css(body_html), 'html', 'utf-8')
            msg.attach(part2)

        with smtplib.SMTP(smtp_server, smtp_port) as server:
            server.starttls()
            server.login(smtp_user, smtp_password)
            server.sendmail(smtp_user, to, msg.as_string())

        print(f"Email sent successfully to {to}")
        return True

    except Exception as e:
        print(f"Error sending email: {e}", file=sys.stderr)
        return False


def main():
    """CLI 진입점

    ============================================================
    [Gmail 사전 설정 가이드]
    ============================================================

    1. Google 계정 2단계 인증 활성화
       - https://myaccount.google.com/security 접속
       - '2단계 인증' 클릭 → 활성화

    2. Gmail 앱 비밀번호 생성
       - https://myaccount.google.com/apppasswords 접속
       - '앱 선택' → '메일', '기기 선택' → '기타(직접 입력)' → 이름 입력
       - 생성된 16자리 앱 비밀번호 복사 (공백 제거 후 사용)

    3. Gmail SMTP 설정 확인
       - Gmail → 설정(톱니바퀴) → '모든 설정 보기'
       - '전달 및 POP/IMAP' 탭 → IMAP 사용 → '변경사항 저장'

    4. .env 파일 생성 (저장소 루트, scripts/ 의 상위 폴더)
       --------------------------------------------------
       SMTP_SERVER=smtp.gmail.com
       SMTP_PORT=587
       SMTP_USER=your-email@gmail.com
       SMTP_PASSWORD=abcd efgh ijkl mnop   # 앱 비밀번호 (공백 포함 가능)
       --------------------------------------------------

    5. .env에 수신자 설정
       RECIPIENTS=user1@example.com,user2@example.com
       RECIPIENTS_AI=user3@example.com        # 선택. 주제별 추가 수신자 (RECIPIENTS 에 더해 발송)

    6. 의존 패키지 설치
       pip install -r scripts/requirements.txt

    7. 실행 예시
       python scripts/email_sender.py "제목" "본문 텍스트"
    ============================================================
    """
    if len(sys.argv) < 3:
        print("Usage: python scripts/email_sender.py <subject> <body_text> [<body_html>]")
        print("Environment variables: SMTP_SERVER, SMTP_PORT, SMTP_USER, SMTP_PASSWORD, RECIPIENTS")
        sys.exit(1)

    subject = sys.argv[1]
    body_text = sys.argv[2]
    body_html = sys.argv[3] if len(sys.argv) > 3 else None

    recipients = get_recipients()
    if not recipients:
        print("Error: RECIPIENTS environment variable is not set or empty.", file=sys.stderr)
        sys.exit(1)

    print(f"Sending to {len(recipients)} recipient(s): {', '.join(recipients)}")
    all_success = True
    for to in recipients:
        if not send_email(to, subject, body_text, body_html):
            all_success = False

    if not all_success:
        sys.exit(1)


if __name__ == "__main__":
    main()
