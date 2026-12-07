# -*- coding: utf-8 -*-
"""PTA CDP 统一自动答题引擎（判断题 / 选择题 / 程序填空题）。

通过 Playwright CDP 连接专用 Edge 调试窗口（127.0.0.1:9222）：
- 自动识别当前可见的 PTA 题型页面（判断题 type/1、单选题 type/2、程序填空题 type/5）；
- 支持手动锁定题型与编程语言联动（C / C++ / Python / Java）；
- 低置信度自动多轮采样投票，每题写入后回读校验；
- 全部完成后仅点击“保存”，绝不点击“交卷/提交”；
- 支持随时通过 cancel_event 中止并实时回调进度。
"""

from __future__ import annotations

import json
import re
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from playwright.sync_api import sync_playwright

from pta_code_engine import API_URL, MODEL, read_api_key

CDP_URL = "http://127.0.0.1:9222"
BASE_DIR = Path(__file__).resolve().parent

LANG_DESC = {
    "c": "标准 C 语言",
    "cpp": "标准 C++17 语言",
    "python": "Python 3 语言",
    "java": "Java 语言",
}

TYPE_LABELS = {
    "judge": "判断题",
    "choice": "选择题",
    "fill": "程序填空题",
}


@dataclass
class CdpRunResult:
    question_type: str
    total: int
    succeeded: int
    errors: int
    saved: bool
    cancelled: bool


# ---------------------------------------------------------------------------
# 调试浏览器检测与启动
# ---------------------------------------------------------------------------

def is_cdp_ready(timeout: float = 1.5) -> bool:
    try:
        req = urllib.request.Request(f"{CDP_URL}/json/version", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def launch_pta_browser() -> None:
    """拉起专用 PTA 调试 Edge（9222 端口）。"""
    ps1 = BASE_DIR / "start_pta_browser.ps1"
    if not ps1.exists():
        raise RuntimeError(f"找不到 {ps1.name}")
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    subprocess.Popen(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ps1),
        ],
        cwd=str(BASE_DIR),
        creationflags=no_win,
    )


# ---------------------------------------------------------------------------
# DeepSeek API 调用与解析
# ---------------------------------------------------------------------------

def _api_call(
    messages: List[dict],
    temperature: float,
    max_tokens: int = 400,
    cancel_event: Optional[threading.Event] = None,
) -> str:
    api_key = read_api_key()
    payload = {
        "model": MODEL,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "stream": False,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Bearer {api_key}",
    }

    last_err = ""
    for attempt in range(3):
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("已中止")
        try:
            req = urllib.request.Request(API_URL, data=data, headers=headers, method="POST")
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=90, context=ctx) as resp:
                raw = resp.read().decode("utf-8")
            obj = json.loads(raw)
            return obj["choices"][0]["message"]["content"]
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 + attempt * 2)
                continue
            raise RuntimeError(f"API 调用失败：{last_err}")
        except Exception as exc:
            last_err = str(exc).replace(api_key, "***")
            if attempt < 2:
                time.sleep(1 + attempt)
                continue
    raise RuntimeError(f"API 调用失败：{last_err}")


def _extract_json_obj(content: str) -> Tuple[str, Optional[dict]]:
    text = (content or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.I)
    text = re.sub(r"\s*```$", "", text)
    m = re.search(r"\{.*\}", text, flags=re.S)
    obj = None
    if m:
        try:
            parsed = json.loads(m.group(0))
            if isinstance(parsed, dict):
                obj = parsed
        except Exception:
            obj = None
    return text, obj


def _parse_judge_answer(content: str) -> Optional[dict]:
    text, obj = _extract_json_obj(content)
    answer = None
    confidence = 0.5
    if obj:
        raw = obj.get("answer", obj.get("Answer", obj.get("result", "")))
        if isinstance(raw, bool):
            answer = "T" if raw else "F"
        else:
            s = str(raw).strip().upper()
            if s in ("T", "TRUE", "对", "正确", "是"):
                answer = "T"
            elif s in ("F", "FALSE", "错", "错误", "否"):
                answer = "F"
        try:
            confidence = float(obj.get("confidence", 0.5))
        except Exception:
            confidence = 0.5
    if answer is None:
        m2 = re.search(r"(?<![A-Za-z])([TF])(?![A-Za-z])", text)
        if m2:
            answer = m2.group(1)
    if answer not in ("T", "F"):
        return None
    return {"answer": answer, "confidence": max(0.0, min(1.0, confidence))}


def _parse_choice_answer(content: str) -> Optional[dict]:
    text, obj = _extract_json_obj(content)
    answer = None
    confidence = 0.5
    if obj:
        raw = obj.get("answer", obj.get("Answer", obj.get("result", "")))
        s = str(raw).strip().upper()
        m0 = re.match(r"^\s*([A-F])(?:\b|[\.、\)])", s)
        if m0:
            answer = m0.group(1)
        try:
            confidence = float(obj.get("confidence", 0.5))
        except Exception:
            confidence = 0.5
    if answer is None:
        m2 = re.search(r"(?<![A-Za-z])([A-F])(?![A-Za-z])", text)
        if m2:
            answer = m2.group(1)
    if answer not in ("A", "B", "C", "D", "E", "F"):
        return None
    return {"answer": answer, "confidence": max(0.0, min(1.0, confidence))}


def _parse_fill_answer(content: str, expected: int) -> Optional[dict]:
    _, obj = _extract_json_obj(content)
    if not obj:
        return None
    raw = obj.get("answers", obj.get("Answers", obj.get("answer", None)))
    if not isinstance(raw, list) or len(raw) != expected:
        return None
    answers = []
    for item in raw:
        a = str(item).strip()
        a = re.sub(r"^\s*\d+\s*[\.、:：]\s*", "", a)
        a = a.strip().strip("`")
        if not a:
            return None
        answers.append(a)
    try:
        confidence = float(obj.get("confidence", 0.5))
    except Exception:
        confidence = 0.5
    return {"answers": answers, "confidence": max(0.0, min(1.0, confidence))}


def _vote_single(results: List[dict]) -> dict:
    counts = Counter(r["answer"] for r in results)
    top = counts.most_common()
    if len(top) == 1:
        best_ans = top[0][0]
    else:
        max_c = top[0][1]
        tied = [a for a, c in counts.items() if c == max_c]
        if len(tied) == 1:
            best_ans = tied[0]
        else:
            best_ans = max(results, key=lambda r: r["confidence"])["answer"]
    cands = [r for r in results if r["answer"] == best_ans]
    return max(cands, key=lambda r: r["confidence"])


def ask_judge_ai(
    question: str,
    language: str = "c",
    min_confidence: float = 0.75,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    lang_desc = LANG_DESC.get(language, LANG_DESC["c"])
    system = (
        f"你是 {lang_desc} 判断题解答器。请判断题目中的陈述或代码是否正确。"
        f"只考虑 {lang_desc}。只输出一个 JSON 对象，不要 Markdown，不要解释："
        '{"answer":"T"或"F","confidence":0到1之间的小数}。T 表示正确，F 表示错误。'
    )
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": f"题目：\n{question}"}]
    results: List[dict] = []
    first = _parse_judge_answer(_api_call(msgs, 0.2, 300, cancel_event))
    if first:
        results.append(first)
        if first["confidence"] >= min_confidence:
            return first
    for _ in range(2):
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("已中止")
        try:
            r = _parse_judge_answer(_api_call(msgs, 0.7, 300, cancel_event))
            if r:
                results.append(r)
        except Exception:
            if cancel_event and cancel_event.is_set():
                raise
    if not results:
        raise RuntimeError("未能解析判断题答案")
    return _vote_single(results)


def ask_choice_ai(
    question: str,
    language: str = "c",
    min_confidence: float = 0.75,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    lang_desc = LANG_DESC.get(language, LANG_DESC["c"])
    system = (
        f"你是 {lang_desc} 单选题解答器。请阅读题目和选项，选出唯一正确答案。"
        f"只考虑 {lang_desc}。只输出一个 JSON 对象，不要 Markdown，不要解释："
        '{"answer":"A"或"B"或"C"或"D","confidence":0到1之间的小数}'
    )
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": f"题目和选项：\n{question}"}]
    results: List[dict] = []
    first = _parse_choice_answer(_api_call(msgs, 0.2, 300, cancel_event))
    if first:
        results.append(first)
        if first["confidence"] >= min_confidence:
            return first
    for _ in range(2):
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("已中止")
        try:
            r = _parse_choice_answer(_api_call(msgs, 0.7, 300, cancel_event))
            if r:
                results.append(r)
        except Exception:
            if cancel_event and cancel_event.is_set():
                raise
    if not results:
        raise RuntimeError("未能解析选择题答案")
    return _vote_single(results)


def ask_fill_ai(
    description: str,
    code: str,
    count: int,
    language: str = "c",
    min_confidence: float = 0.75,
    cancel_event: Optional[threading.Event] = None,
) -> List[str]:
    lang_desc = LANG_DESC.get(language, LANG_DESC["c"])
    if language == "python":
        syntax_rule = "严格符合 Python 3 语法，不要添加多余分号；注意冒号与表达式上下文。"
    else:
        syntax_rule = (
            "按上下文判断分号：空是独立语句且后面没有分号时，答案末尾必须补分号；"
            "如果空后面已经有分号，不要重复分号。"
        )
    system = (
        f"你是 {lang_desc} 程序填空题解答器。下面代码中的 [[BLANK_1]]、[[BLANK_2]] ... "
        "是需要填写的空。请根据题目和上下文，只填这些空，不改变其他代码。"
        "每个空只输出要填入的代码片段；不要重复空标记，不要解释。"
        "只输出一个 JSON 对象，不要 Markdown："
        '{"answers":["第一个空的代码","第二个空的代码"],"confidence":0到1之间的小数}'
        "。answers 数量必须严格等于空的数量。"
        "特别注意数制：题目要求十进制结果时，用乘 10 拼接十进制位；不要把十进制结果写成二进制。"
        + syntax_rule
    )
    user = f"题目：\n{description}\n\n带空代码（共 {count} 个空）：\n{code}"
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    results: List[dict] = []
    first = _parse_fill_answer(_api_call(msgs, 0.2, 1600, cancel_event), count)
    if first:
        results.append(first)
        if first["confidence"] >= min_confidence:
            return first["answers"]
    for _ in range(2):
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("已中止")
        try:
            r = _parse_fill_answer(_api_call(msgs, 0.7, 1600, cancel_event), count)
            if r:
                results.append(r)
        except Exception:
            if cancel_event and cancel_event.is_set():
                raise
    if not results:
        raise RuntimeError("未能解析程序填空答案")

    best_answers: List[str] = []
    for idx in range(count):
        vals = [r["answers"][idx] for r in results]
        counts = Counter(vals)
        top = counts.most_common()
        if len(top) == 1:
            chosen = top[0][0]
        else:
            max_c = top[0][1]
            tied = [v for v, c in counts.items() if c == max_c]
            if len(tied) == 1:
                chosen = tied[0]
            else:
                best = max(
                    (r for r in results if r["answers"][idx] in tied),
                    key=lambda r: r["confidence"],
                )
                chosen = best["answers"][idx]
        best_answers.append(chosen)
    return best_answers


# ---------------------------------------------------------------------------
# PTA 页面识别与 DOM 读写
# ---------------------------------------------------------------------------

def _clean_question(text: str) -> str:
    lines: List[str] = []
    for raw in (text or "").splitlines():
        s = raw.strip()
        if not s:
            if lines and lines[-1] != "":
                lines.append("")
            continue
        if s in {"复制内容", "格式", "全屏", "收起", "展开", "▸", "▾", "▼"}:
            continue
        if re.fullmatch(r"\[\s*(?:C(?:\+\+)?|Python|Java)\s*\]", s, flags=re.I):
            continue
        if s in {"T", "F"}:
            continue
        if re.fullmatch(r"\d{1,3}", s):
            continue
        lines.append(s)
    while lines and lines[0] == "":
        lines.pop(0)
    while lines and lines[-1] == "":
        lines.pop()
    out = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", out).strip()


def _detect_page_type(page) -> str:
    url = page.url or ""
    if "pintia.cn" not in url:
        return ""
    if "/exam/problems/type/1" in url:
        return "judge"
    if "/exam/problems/type/2" in url:
        return "choice"
    if "/exam/problems/type/5" in url:
        return "fill"
    try:
        title = page.title() or ""
    except Exception:
        title = ""
    if "判断题" in title:
        return "judge"
    if "单选题" in title or "选择题" in title:
        return "choice"
    if "程序填空" in title:
        return "fill"
    return ""


def _is_page_visible(page) -> bool:
    try:
        return bool(page.evaluate("() => document.visibilityState === 'visible'"))
    except Exception:
        return False


def find_pta_page(browser, target_type: str = "cdp_auto") -> Tuple[object, str]:
    pages = []
    for ctx in browser.contexts:
        pages.extend(ctx.pages)

    candidates: List[Tuple[bool, object, str]] = []
    for page in pages:
        ptype = _detect_page_type(page)
        if not ptype:
            continue
        if target_type != "cdp_auto" and ptype != target_type:
            continue
        candidates.append((_is_page_visible(page), page, ptype))

    if not candidates:
        if target_type == "cdp_auto":
            raise RuntimeError("未找到 PTA 判断/选择/程序填空页面，请先在调试浏览器中打开对应题型页。")
        raise RuntimeError(f"未找到 PTA {TYPE_LABELS.get(target_type, target_type)}页面，请先打开对应页面。")

    # 优先选择当前可见标签页，否则取最后一个匹配页
    visible = [c for c in candidates if c[0]]
    chosen = visible[-1] if visible else candidates[-1]
    return chosen[1], chosen[2]


def _read_radio_questions(page, is_judge: bool) -> List[Dict]:
    page.wait_for_function(
        "() => document.querySelectorAll('input[type=radio]').length >= 2",
        timeout=20000,
    )
    groups = page.eval_on_selector_all(
        "input[type=radio]",
        """els => {
            const seen = new Set();
            const out = [];
            for (const e of els) {
                if (!seen.has(e.name)) { seen.add(e.name); out.push(e.name); }
            }
            return out;
        }""",
    )
    questions: List[Dict] = []
    for qid in groups:
        block = page.locator(f'div[id="{qid}"]')
        if block.count() == 0:
            continue
        block_text = block.first.inner_text()
        m = re.search(r"(?m)^\s*(\d+-\d+)\s*$", block_text)
        num = m.group(1) if m else "?"
        content_el = block.first.locator("div.space-y-4")
        raw = content_el.first.inner_text() if content_el.count() > 0 else block_text
        text = _clean_question(raw) or _clean_question(block_text)
        questions.append({"qid": qid, "num": num, "text": text})
    return questions


def _select_radio_answer(page, qid: str, answer: str, is_judge: bool) -> None:
    suffix = ("TRUE" if answer == "T" else "FALSE") if is_judge else answer.upper()
    radio = page.locator(f'input[id="input-radio-option-{qid}-{suffix}"]')
    if radio.count() == 0:
        raise RuntimeError(f"找不到题 {qid} 的 {answer} 选项")
    radio.first.scroll_into_view_if_needed(timeout=5000)
    try:
        radio.first.check(force=True, timeout=5000)
    except Exception:
        label = page.locator(f'label[for="input-radio-option-{qid}-{suffix}"]')
        if label.count() == 0:
            raise
        label.first.click(timeout=5000)
    page.wait_for_timeout(40)
    if not radio.first.is_checked():
        raise RuntimeError(f"题 {qid} 的 {answer} 选项未成功选中")


def _get_fill_description(block) -> str:
    try:
        md = block.locator("div.rendered-markdown").first
        if md.count() == 0:
            return ""
        ps = md.locator("p")
        texts = []
        for i in range(ps.count()):
            try:
                t = (ps.nth(i).inner_text() or "").strip()
                if t:
                    texts.append(t)
            except Exception:
                pass
        if texts:
            return "\n".join(texts).strip()
        raw = md.inner_text()
        return raw.split("[ C")[0].strip()
    except Exception:
        return ""


def _get_fill_combined_code(block) -> dict:
    return block.evaluate(
        """el => {
            let n = 0;
            const chunks = [];
            function walkP(node) {
                if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
                if (node.nodeType !== Node.ELEMENT_NODE) return '';
                if (node.tagName === 'BR') return '\\n';
                if (node.id && node.id.startsWith('blank')) {
                    n++;
                    return `[[BLANK_${n}]]`;
                }
                let s = '';
                for (const child of node.childNodes) s += walkP(child);
                return s;
            }
            const items = Array.from(el.querySelectorAll('p, .cm-editor'));
            for (const item of items) {
                if (item.tagName === 'P') {
                    chunks.push(walkP(item));
                    continue;
                }
                if (!item.querySelector('input')) continue;
                for (const line of item.querySelectorAll('.cm-line')) {
                    let text = line.innerText;
                    const inputs = line.querySelectorAll('input');
                    for (const inp of inputs) {
                        n++;
                        const wrap = inp.closest('span.inline-flex') || inp.parentElement;
                        const label = wrap ? (wrap.innerText || '').trim() : '';
                        if (label && text.includes(label)) {
                            text = text.replace(label, `[[BLANK_${n}]]`);
                        } else {
                            text = text.replace(/\\d+\\s*分/, `[[BLANK_${n}]]`);
                        }
                    }
                    chunks.push(text);
                }
                chunks.push('');
            }
            return {code: chunks.join('\\n').trim(), blanks: n};
        }"""
    )


def _read_fill_questions(page) -> List[Dict]:
    page.wait_for_function(
        "() => document.querySelectorAll('input').length >= 1",
        timeout=20000,
    )
    blocks = page.locator("div.pt-2.pl-4.scroll-mt-0")
    questions: List[Dict] = []
    for i in range(blocks.count()):
        block = blocks.nth(i)
        input_count = block.locator("input").count()
        if input_count == 0:
            continue
        text = block.inner_text()
        m = re.search(r"(?m)^\s*(\d+-\d+)\s*$", text)
        num = m.group(1) if m else "?"
        desc = _get_fill_description(block)
        data = _get_fill_combined_code(block)
        code = (data.get("code") or "").strip()
        blanks = int(data.get("blanks") or 0)
        if not code or blanks <= 0:
            continue
        questions.append(
            {
                "block": block,
                "num": num,
                "desc": desc,
                "code": code,
                "count": blanks,
            }
        )
    return questions


def _fill_blank_answers(q: Dict, answers: List[str]) -> None:
    inputs = q["block"].locator("input")
    if inputs.count() != q["count"]:
        raise RuntimeError(f"题 {q['num']} 有 {inputs.count()} 个输入框，但解析到 {q['count']} 个空")
    for i, ans in enumerate(answers):
        box = inputs.nth(i)
        box.scroll_into_view_if_needed(timeout=5000)
        box.click(timeout=5000)
        box.fill(ans, timeout=5000)
        q["block"].page.wait_for_timeout(30)
        if (box.input_value() or "").strip() != ans.strip():
            raise RuntimeError(f"题 {q['num']} 第 {i + 1} 个空填写校验不一致")


def _save_all(page) -> None:
    save = page.get_by_role("button", name="保存", exact=True)
    if save.count() != 1:
        raise RuntimeError("未唯一找到“保存”按钮")
    save.first.scroll_into_view_if_needed(timeout=5000)
    save.first.click(timeout=5000)
    page.wait_for_timeout(600)


# ---------------------------------------------------------------------------
# 统一调度入口
# ---------------------------------------------------------------------------

def run_pta_cdp_task(
    target_type: str = "cdp_auto",
    language: str = "c",
    min_confidence: float = 0.75,
    auto_save: bool = True,
    cancel_event: Optional[threading.Event] = None,
    status_cb: Optional[Callable[[str], None]] = None,
) -> CdpRunResult:
    """通过 CDP 自动完成当前 PTA 判断题 / 选择题 / 程序填空题页面。"""

    def emit(msg: str) -> None:
        if status_cb:
            status_cb(msg)

    emit("正在连接 PTA 调试浏览器 (9222)...")
    if not is_cdp_ready(1.5):
        raise RuntimeError("未连接调试浏览器，请先点[开浏览器]并打开 PTA 题目页")

    with sync_playwright() as p:
        try:
            browser = p.chromium.connect_over_cdp(CDP_URL)
        except Exception as exc:
            raise RuntimeError(f"CDP 连接失败：{exc}")

        page, qtype = find_pta_page(browser, target_type=target_type)
        label = TYPE_LABELS.get(qtype, qtype)
        emit(f"已识别 PTA {label}，正在读取题目...")

        succeeded = 0
        errors = 0
        cancelled = False
        saved = False

        if qtype in ("judge", "choice"):
            is_judge = qtype == "judge"
            questions = _read_radio_questions(page, is_judge=is_judge)
            total = len(questions)
            if total == 0:
                raise RuntimeError(f"当前{label}页面未读取到题目")

            for idx, q in enumerate(questions, 1):
                if cancel_event and cancel_event.is_set():
                    cancelled = True
                    break
                num = q["num"]
                if not q["text"]:
                    errors += 1
                    continue
                emit(f"{label} {idx}/{total} ({num}) 求解中...")
                try:
                    if is_judge:
                        res = ask_judge_ai(q["text"], language, min_confidence, cancel_event)
                    else:
                        res = ask_choice_ai(q["text"], language, min_confidence, cancel_event)
                    if cancel_event and cancel_event.is_set():
                        cancelled = True
                        break
                    _select_radio_answer(page, q["qid"], res["answer"], is_judge=is_judge)
                    succeeded += 1
                    emit(f"{label} {idx}/{total} ({num}) -> {res['answer']}")
                except Exception as exc:
                    if cancel_event and cancel_event.is_set():
                        cancelled = True
                        break
                    errors += 1
                    emit(f"{label} {num} 跳过：{str(exc)[:20]}")
        else:
            questions = _read_fill_questions(page)
            total = len(questions)
            if total == 0:
                raise RuntimeError("当前程序填空页未读取到填空题")

            for idx, q in enumerate(questions, 1):
                if cancel_event and cancel_event.is_set():
                    cancelled = True
                    break
                num = q["num"]
                emit(f"程序填空 {idx}/{total} ({num}, {q['count']}空) 求解中...")
                try:
                    answers = ask_fill_ai(
                        q["desc"], q["code"], q["count"], language, min_confidence, cancel_event
                    )
                    if cancel_event and cancel_event.is_set():
                        cancelled = True
                        break
                    _fill_blank_answers(q, answers)
                    succeeded += 1
                    emit(f"程序填空 {idx}/{total} ({num}) 已填写")
                except Exception as exc:
                    if cancel_event and cancel_event.is_set():
                        cancelled = True
                        break
                    errors += 1
                    emit(f"填空 {num} 跳过：{str(exc)[:20]}")

        if not cancelled and auto_save and succeeded > 0:
            emit(f"正在保存{label}...")
            try:
                _save_all(page)
                saved = True
            except Exception as exc:
                errors += 1
                emit(f"保存失败：{exc}")

        return CdpRunResult(
            question_type=qtype,
            total=total,
            succeeded=succeeded,
            errors=errors,
            saved=saved,
            cancelled=cancelled,
        )
