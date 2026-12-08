"""返す文の扱い（決定記録 0168 §2.3 の数値の検査 / §2.4）。

- 通知を起こす記法（`<!channel>` `<!here>` `<@U…>` など）と `<…|…>` のリンクを取り除く
- Markdown の太字 `**…**` を Slack の mrkdwn の太字 `*…*` に直す（#379）
- 太字の `*` が日本語の文字に接するときは空白を挟む（#443）
- `&` `<` `>` を Slack の規則でエスケープする
- 1 投稿の長さで切る
- ツールの結果に無い数値があれば末尾に未検証の印を付ける（答えは捨てない。0168 §5 の 5）
"""

from __future__ import annotations

import re
from collections.abc import Iterable

UNAVAILABLE_TEXT = "いま AI が使えません。ダッシュボードで確かめてください。"
"""LLM が使えない（止まっている・上限・鍵が無い）ときの固定の文（0168 §2.4）。

値を自分で作らない。
"""

NO_ANSWER_TEXT = "答えを作れませんでした。ダッシュボードで確かめてください。"
"""LLM は応じたが、返す文が空だったとき。"""

WAIT_TEXT = "少し待ってください。質問が続いたので、しばらくしてからもう一度聞いてください。"
"""1 ユーザーの質問の回数の上限に達したとき（0168 §2.5）。"""

UNVERIFIED_MARK = "※ ツールの結果に無い数値を含みます（未検証）"
"""答えの数値の検査（0168 §2.3 / 0143 §2.11 と同じ形）で印を付けるときの文。"""

_SPECIAL = re.compile(r"<(?:[!@#]|[a-zA-Z][a-zA-Z0-9+.-]*:)[^<>]*>|<[^<>|]*\|[^<>]*>")
"""Slack の特別な記法。通知（`<!channel>` `<!here>` `<!everyone>` `<!subteam^…>`）・
ユーザーとチャンネルへの言及（`<@U…>` `<#C…>`）・リンク（`<https://…>` `<mailto:…>` `<…|…>`）。

山括弧の全部を消すと「温度 < 50 かつ > 30」のような地の文まで消えるので、記法の形だけを消す。
残った `<` `>` は下のエスケープで記法として読まれなくなる。
"""

_BARE_URL = re.compile(
    r"(?:(?<![A-Za-z0-9+.-])[a-zA-Z][a-zA-Z0-9+.-]*://|(?<![A-Za-z0-9.-])www\.)[^\s<>()（）「」『』【】、。，．！？・]+"
)
"""山括弧で囲まない素の URL（`https://…` `www.…`）。

Slack は押せるリンクにするので消す（PR #376 の指摘）。空白・括弧・日本語の句読点までを
URL とみなし（日本語のドメインも消す）、続く文は残す。前に日本語が空白なしで付いても
見つける（`\b` は日本語も単語の文字と見るので使わない）。投稿では Slack の URL の
自動リンクも止める（`parse: none`）。
"""

LINK_OMITTED = "（リンクは省きました）"

_BROADCAST = re.compile(r"@(channel|here|everyone)\b", re.IGNORECASE)
"""地の文の `@here` など。

`chat.postMessage` は既定では通知にしないが、念のため全角の `＠` にする。
"""

_MARKDOWN_BOLD = re.compile(r"\*\*(?=\S)([^\n]+?)(?<=\S)\*\*")
"""Markdown の太字 `**…**`（1 行の中で、内側の両端が空白でないもの）。

LLM は Markdown の太字を書くが、Slack の mrkdwn では `**` は記号のまま出る（#379）。
内側の両端が空白のもの（`** 注意 **`）は Markdown でも太字ではないので直さない。
"""

_STRAY_BOLD = re.compile(r"(?<![0-9])\*\*|\*\*(?![0-9])")
"""対にならずに残った `**`。

記号のまま出るので消す。ただし数字に挟まれたもの（`2**10`）は残す。消すと `210` という
**ツールの結果に無い数値**ができてしまい、数値の検査（検査は直す前の文で行う）をすり抜ける。
"""

_SLACK_BOLD = re.compile(r"\*(?=[^\s*])([^*\n]+?)(?<=[^\s*])\*")
"""mrkdwn の太字 `*…*`（1 行の中で、内側の両端が空白でないもの）。"""


def _pad_bold(match: re.Match[str]) -> str:
    """外側が空白でない ASCII 以外の文字（`、` や日本語）なら、その側に空白を挟む（#443）。

    Slack の `*…*` は外側が空白・行の端などのときだけ太字になり、`、*724 rpm*` は
    `*` が記号のまま出る。ASCII の英数字に接するもの（`2*3*4`）は太字の意図ではないので
    触らない。空白を足すだけなので数値は増えない（数値の検査は直す前の文で行う）。
    """
    text = match.string
    start, end = match.span()
    before = " " if start > 0 and _needs_space(text[start - 1]) else ""
    after = " " if end < len(text) and _needs_space(text[end]) else ""
    return f"{before}{match.group(0)}{after}"


def _needs_space(char: str) -> bool:
    return not char.isspace() and not char.isascii()


_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

_PARTIAL_ENTITY = re.compile(r"&[a-z]{0,3}$")
"""切った末尾に残った途中のエスケープ（`&am` など）。"""

NUMBER = re.compile(r"(?:(?<![0-9])[-+−])?\d+(?:\.\d+)?")
"""数値らしきもの。符号は**数字の直後でないとき**だけ数値の一部とみなす。

`2026-10-23` を `2026` / `10` / `23` と読む（`-10` と読まない）。`−`（U+2212）も負の符号。
"""


def sanitize(text: str) -> str:
    """LLM の文から記法を取り除き、Slack の規則でエスケープする。"""
    cleaned = _CONTROL.sub("", text)
    cleaned = _SPECIAL.sub("", cleaned)
    cleaned = _BARE_URL.sub(LINK_OMITTED, cleaned)
    cleaned = _BROADCAST.sub(lambda m: f"＠{m.group(1)}", cleaned)
    # URL を消した後に直す。先に直すと `**https://…**` の閉じの `*` を URL が飲み込み、
    # `*` が 1 つだけ残る。エスケープは `*` を変えないので、その前でも後でも同じ
    cleaned = _MARKDOWN_BOLD.sub(r"*\1*", cleaned)
    cleaned = _STRAY_BOLD.sub("", cleaned)
    cleaned = _SLACK_BOLD.sub(_pad_bold, cleaned)
    return cleaned.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").strip()


def compose(text: str, *, verified: bool, max_chars: int) -> str:
    """返す 1 投稿を作る。**印は切らずに残す**（本文のほうを短くする）。"""
    body = sanitize(text)
    if not body:
        # 記法とリンクを消したら何も残らなかった。空の投稿は Slack が拒むので固定の文にする
        return fixed(NO_ANSWER_TEXT, max_chars=max_chars)
    mark = "" if verified else f"\n{UNVERIFIED_MARK}"
    limit = max_chars - len(mark)
    if len(body) > limit:
        body = _PARTIAL_ENTITY.sub("", body[: max(limit - 1, 0)]) + "…"
    return f"{body}{mark}"


def fixed(text: str, *, max_chars: int) -> str:
    """固定の文（エスケープの要らない文だけ）。"""
    return text[:max_chars]


def number_values(text: str) -> frozenset[float]:
    """文の中の数値の集合（ツールの結果の JSON から許す数値を作る）。"""
    return frozenset(_value(token) for token in NUMBER.findall(text))


def invented_numbers(text: str, allowed: Iterable[float] | frozenset[float]) -> list[str]:
    """`allowed` に無い数値。`45.2` と `45.20` は同じ値とみなす。符号は含めて比べる。"""
    allowed_set = frozenset(allowed)
    return [token for token in NUMBER.findall(text) if _value(token) not in allowed_set]


def _value(token: str) -> float:
    return float(token.replace("−", "-"))
