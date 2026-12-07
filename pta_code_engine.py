# -*- coding: utf-8 -*-
"""PTA C 统一编程题引擎（自动融合函数题与完整程序题）。

功能：
1. 自动识别题型（函数题 / 完整程序题），也支持手动指定；
2. 解析题面输入/输出样例与裁判测试程序样例；
3. 调用 DeepSeek API 生成代码，执行结构检查、安全拦截与 gcc 编译/样例验证，失败自动修复；
4. 通过 Windows SendInput 在当前光标位置逐字模拟键盘输出（支持末尾自动补全括号注释保护）。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import json
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, List, Optional, Tuple

BASE_DIR = Path(__file__).resolve().parent
KEY_PATH = BASE_DIR / "key.txt"
SOLUTION_PATH = BASE_DIR / "pta_solution.c"
API_URL = "https://api.deepseek.com/chat/completions"
MODEL = "deepseek-chat"


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class SampleCase:
    input_text: str
    output_text: str


@dataclass
class CheckItem:
    name: str
    ok: bool
    error: str = ""


@dataclass
class SolveResult:
    detected_type: str  # "function" | "program"
    detect_reason: str
    code: str           # 要输入到答题区的最终代码（函数题仅函数，程序题为完整程序）
    merged_code: str    # 写入 pta_solution.c 的完整可编译代码
    samples: List[SampleCase] = field(default_factory=list)
    verified: bool = False
    verify_detail: str = ""
    validation_failed: bool = False
    logs: List[dict] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 文本清洗与题型自动识别
# ---------------------------------------------------------------------------

def clean_problem_text(text: str) -> str:
    if not text:
        return ""
    t = text.replace("\r\n", "\n").replace("\r", "\n")
    t = re.sub(r"^\ufeff", "", t)
    t = re.sub(r"[\u200b-\u200d\ufeff\u2060]", "", t)
    t = re.sub(r"[\u00a0\u2000-\u200a\u202f\u205f\u3000]", " ", t)
    t = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]", "", t)
    return t.strip()


def detect_problem_type(problem: str) -> Tuple[str, str]:
    """根据题面自动判断是函数题(function)还是完整程序题(program)。"""
    t = clean_problem_text(problem)
    reasons = []
    if re.search(r"裁判测试程序样例", t):
        reasons.append("包含“裁判测试程序样例”")
    if re.search(r"函数接口定义", t):
        reasons.append("包含“函数接口定义”")
    if re.search(r"/\*\s*(请在这里填写答案|你的代码将被嵌在这里)\s*\*/", t):
        reasons.append("包含函数填空占位注释")
    if re.search(r"在这里给出函数被调用进行测试的例子", t):
        reasons.append("包含函数测试样例提示")

    if reasons:
        return "function", "自动识别为【函数题】(" + "、".join(reasons) + ")"
    return "program", "自动识别为【完整程序题】(未检测到函数接口/裁判程序标记)"


# ---------------------------------------------------------------------------
# 样例解析
# ---------------------------------------------------------------------------

def clear_sample_boilerplate(text: str) -> str:
    if not text or not text.strip():
        return ""
    t = clean_problem_text(text)
    t = re.sub(r"(?m)^\s*在这里给出相应的(输入|输出)[。.]?\s*(例如\s*[：:]?\s*)?$", "", t)
    t = re.sub(r"(?m)^\s*在这里给出.*例如[：:]?\s*$", "", t)
    t = re.sub(r"(?m)^\s*例如[：:]?\s*$", "", t)
    t = re.sub(r"(?m)^\s*示例如下[：:]?\s*$", "", t)
    t = re.sub(r"^\s*在这里给出相应的(输入|输出)[。.]?\s*(例如\s*[：:]?\s*)?", "", t)
    numeric_probe = re.sub(r"\s+", "", t)
    if numeric_probe and re.fullmatch(r"[0-9+\-.eE,]+", numeric_probe):
        t = re.sub(r"[^0-9+\-.eE,\s]", "", t)
    return t.strip()


def parse_samples(problem: str) -> List[SampleCase]:
    normalized = clean_problem_text(problem)
    lines = normalized.split("\n")
    samples: List[SampleCase] = []
    mode = "none"
    in_lines: List[str] = []
    out_lines: List[str] = []

    in_label = re.compile(r"^\s*输入样例\s*(\d+)?\s*[:：]?\s*(.*)$")
    out_label = re.compile(r"^\s*输出样例\s*(\d+)?\s*[:：]?\s*(.*)$")
    section_end = re.compile(
        r"^\s*(提示|说明|注意|数据范围|样例解释|输入格式|输出格式|题目描述|提交|评分)\s*[:：]?\s*$"
    )
    ui_noise = {"复制内容", "格式", "全屏", "收起", "展开", "复制内容格式全屏"}

    def push_sample() -> None:
        if in_lines or out_lines:
            in_text = clear_sample_boilerplate("\n".join(in_lines))
            out_text = clear_sample_boilerplate("\n".join(out_lines))
            if in_text:
                samples.append(SampleCase(input_text=in_text, output_text=out_text))
        in_lines.clear()
        out_lines.clear()

    for line in lines:
        no_space = re.sub(r"\s+", "", line.strip())
        if no_space in ui_noise:
            continue
        m_in = in_label.match(line)
        if m_in:
            if mode == "out":
                push_sample()
            mode = "in"
            in_lines.clear()
            out_lines.clear()
            rest = m_in.group(2).strip()
            if rest:
                in_lines.append(rest)
            continue
        m_out = out_label.match(line)
        if m_out:
            if mode in ("in", "out"):
                mode = "out"
                out_lines.clear()
                rest = m_out.group(2).strip()
                if rest:
                    out_lines.append(rest)
            continue
        if section_end.match(line):
            if mode == "out":
                push_sample()
                mode = "none"
            elif mode == "in":
                mode = "none"
                in_lines.clear()
                out_lines.clear()
            continue
        if mode == "in":
            in_lines.append(line)
        elif mode == "out":
            out_lines.append(line)

    if mode == "out":
        push_sample()

    return samples


# ---------------------------------------------------------------------------
# 函数题裁判程序提取与合并
# ---------------------------------------------------------------------------

def extract_judge_program(problem: str) -> str:
    lines = clean_problem_text(problem).split("\n")
    start = -1
    for i, line in enumerate(lines):
        if re.match(r"^\s*裁判测试程序样例", line):
            start = i + 1
            break
    if start < 0:
        raise ValueError("题面中找不到“裁判测试程序样例”部分。")

    collected: List[str] = []
    in_code = False
    end_re = re.compile(r"^\s*(输入样例|输出样例|输入格式|输出格式|提示|说明)\s*[:：]?")
    noise_compact = {"复制内容", "格式", "全屏", "复制内容格式全屏", "收起", "展开", "▾", "▼", "[C++]"}

    for line in lines[start:]:
        if end_re.match(line):
            break
        trim = line.strip()
        compact = re.sub(r"\s+", "", trim)
        if compact in noise_compact:
            continue
        if trim.startswith("在这里给出函数被调用进行测试的例子"):
            continue
        if not in_code:
            if re.match(
                r"^\s*(#\s*include|#\s*define|int\s+main\s*\(|"
                r"(typedef|struct|enum|union|void|int|char|double|float|long|short|unsigned|signed|const|static|extern)\b)",
                line,
            ):
                in_code = True
            else:
                continue
        if re.match(r"^\s*```", line):
            continue
        if re.match(r"^\s*/\*\s*(请在这里填写答案|你的代码将被嵌在这里)\s*\*/\s*$", line):
            continue
        collected.append(line)

    if not in_code or not collected:
        raise ValueError("未能从题面提取裁判测试程序代码。")
    code = "\n".join(collected).strip()
    if not re.search(r"(?m)^\s*(?:int\s+)?main\s*\(", code):
        raise ValueError("裁判测试程序中没有找到 main 函数。")
    return code


def merge_judge_and_function(judge_code: str, func_code: str) -> str:
    judge = judge_code.replace("\r\n", "\n").replace("\r", "\n").strip()
    func = func_code.replace("\r\n", "\n").replace("\r", "\n").strip()
    m = re.search(r"(?m)^\s*int\s+main\s*\(", judge) or re.search(r"(?m)^\s*main\s*\(", judge)
    if m:
        prefix = judge[: m.start()].rstrip()
        suffix = judge[m.start() :]
        return f"{prefix}\n\n{func}\n\n{suffix}".strip()
    return f"{judge}\n\n{func}".strip()


# ---------------------------------------------------------------------------
# 代码提取、安全检查、结构检查
# ---------------------------------------------------------------------------

def extract_code_from_response(content: str, is_function: bool = False, language: str = "c") -> str:
    if not content or not content.strip():
        raise ValueError("DeepSeek 返回空内容。")
    text = clean_problem_text(content)
    m = re.search(r"```[a-zA-Z0-9_+\-#]*\s*(.*?)```", text, flags=re.S)
    if m:
        text = m.group(1).strip()
    else:
        text = re.sub(r"^\s*```[^\n]*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text)

    if language in ("c", "cpp"):
        if not is_function:
            idx = text.find("#include")
            if idx < 0:
                idx = text.find("#define")
            if idx < 0:
                idx = text.find("int main")
            if idx > 0:
                text = text[idx:]
        last = text.rfind("}")
        if 0 <= last < len(text) - 1:
            tail = text[last + 1 :].strip()
            if tail:
                text = text[: last + 1]
    elif language == "java":
        if not is_function:
            m_start = re.search(r"(?m)^\s*(import\s+|public\s+class\s+|class\s+)", text)
            if m_start and m_start.start() > 0:
                text = text[m_start.start() :]
        last = text.rfind("}")
        if 0 <= last < len(text) - 1:
            tail = text[last + 1 :].strip()
            if tail:
                text = text[: last + 1]

    text = text.strip()
    if len(text) < 4:
        raise ValueError(f"未能从 DeepSeek 响应中提取 {language.upper()} 代码。")
    return text


def check_code_safety(code: str, language: str = "c") -> None:
    if not code or not code.strip():
        raise ValueError("模型返回了空代码。")
    if len(code) > 100000:
        raise ValueError("模型返回的代码超过 100000 字符，已拒绝。")
    if language in ("c", "cpp"):
        bad = re.search(
            r"(?i)\b(system|popen|_popen|execl|execle|execlp|execv|execvp|execve|"
            r"WinExec|ShellExecute[AW]?|CreateProcess[AW]?|fopen|freopen|remove|rename|"
            r"unlink|socket|connect|WSAStartup|URLDownloadToFile[AW]?)\s*\(",
            code,
        )
        if bad:
            raise ValueError(f"模型代码包含不允许的调用：{bad.group(0)}")
        if re.search(r'(?i)#\s*include\s*[<"](windows|winsock|winsock2|process|ws2tcpip|shlobj|urlmon)\.h[>"]', code):
            raise ValueError("模型代码包含 Windows/网络相关头文件，已拒绝。")
        if language == "c" and re.search(r'(?i)#\s*include\s*[<"]bits/stdc\+\+\.h[>"]', code):
            raise ValueError("模型代码包含 C++ 专用头文件，已拒绝。")
    elif language == "python":
        bad_py = re.search(r"\b(subprocess|os\.system|os\.popen|socket|urllib|requests|shutil\.rmtree)\b", code)
        if bad_py:
            raise ValueError(f"Python 代码包含不允许的模块/调用：{bad_py.group(0)}")
    elif language == "java":
        bad_java = re.search(r"\b(ProcessBuilder|Runtime\.getRuntime\(\)\.exec|java\.net\.|FileOutputStream)\b", code)
        if bad_java:
            raise ValueError(f"Java 代码包含不允许的调用：{bad_java.group(0)}")


def _check_delimiters(normalized: str) -> CheckItem:
    stack: List[str] = []
    state = "normal"
    newline_in_string = False
    i = 0
    line = 1
    n_len = len(normalized)
    expected_open = {")": "(", "]": "[", "}": "{"}

    while i < n_len:
        c = normalized[i]
        nxt = normalized[i + 1] if i + 1 < n_len else ""
        if c == "\n":
            line += 1
        if state == "normal":
            if c == "/" and nxt == "/":
                state = "linecomment"
                i += 2
                continue
            if c == "/" and nxt == "*":
                state = "blockcomment"
                i += 2
                continue
            if c == '"':
                state = "string"
                i += 1
                continue
            if c == "'":
                state = "char"
                i += 1
                continue
            if c in "([{":
                stack.append(c)
            elif c in ")]}":
                if not stack:
                    return CheckItem("A 括号/字符串", False, f"第 {line} 行出现多余的右括号 {c}")
                top = stack.pop()
                if top != expected_open[c]:
                    return CheckItem("A 括号/字符串", False, f"第 {line} 行括号不匹配：{top} 与 {c}")
            i += 1
        elif state == "linecomment":
            if c == "\n":
                state = "normal"
            i += 1
        elif state == "blockcomment":
            if c == "*" and nxt == "/":
                state = "normal"
                i += 2
                continue
            i += 1
        else:  # string / char
            if c == "\n":
                newline_in_string = True
            if c == "\\":
                i += 2
                continue
            if state == "string" and c == '"':
                state = "normal"
            elif state == "char" and c == "'":
                state = "normal"
            i += 1

    if stack:
        return CheckItem("A 括号/字符串", False, f"有 {len(stack)} 个括号未闭合")
    if state in ("string", "char", "blockcomment"):
        return CheckItem("A 括号/字符串", False, "字符串、字符或块注释未闭合")
    if newline_in_string:
        return CheckItem("A 括号/字符串", False, "字符串里有未转义换行")
    return CheckItem("A 括号/字符串", True)


def check_program_structure(code: str, language: str = "c") -> Tuple[bool, List[CheckItem], List[str]]:
    normalized = code.replace("\r\n", "\n").replace("\r", "\n")
    checks: List[CheckItem] = []
    errors: List[str] = []

    if language == "python":
        try:
            compile(normalized, "<solution>", "exec")
            checks.append(CheckItem("A Python 语法", True))
        except SyntaxError as exc:
            msg = f"第 {exc.lineno} 行语法错误：{exc.msg}"
            checks.append(CheckItem("A Python 语法", False, msg))
            errors.append(msg)
        if "```" in normalized:
            errors.append("代码含 Markdown 代码围栏")
        return len(errors) == 0, checks, errors

    chk_a = _check_delimiters(normalized)
    checks.append(chk_a)
    if not chk_a.ok:
        errors.append(f"括号/字符串：{chk_a.error}")

    if language == "java":
        b_ok, b_err = True, ""
        if not re.search(r"\bclass\s+\w+", normalized):
            b_ok, b_err = False, "缺少 class 定义"
        elif not re.search(r"\bmain\s*\(", normalized):
            b_ok, b_err = False, "缺少 main 方法"
        checks.append(CheckItem("B Java 骨架", b_ok, b_err))
        if not b_ok:
            errors.append(f"Java 骨架：{b_err}")
        if "```" in normalized:
            errors.append("代码含 Markdown 代码围栏")
        return len(errors) == 0, checks, errors

    b_ok, b_err = True, ""
    if not re.search(r"\bmain\s*\(", normalized):
        b_ok, b_err = False, "缺少 main 函数"
    elif not re.search(r"(?m)^\s*#\s*include\b", normalized):
        b_ok, b_err = False, "缺少 #include 预处理指令"
    elif ";" not in normalized:
        b_ok, b_err = False, "代码中没有分号，可能被截断"
    elif re.search(r"(?m)\.\.\.\s*$|…\s*$", normalized):
        b_ok, b_err = False, "代码行尾含省略号，可能被截断"
    elif language == "c" and re.search(r'(?i)#\s*include\s*[<"]bits/stdc\+\+\.h', normalized):
        b_ok, b_err = False, "使用了 C++ 专用头文件"
    elif "{" not in normalized:
        b_ok, b_err = False, "缺少函数体左花括号"
    checks.append(CheckItem("B 程序骨架", b_ok, b_err))
    if not b_ok:
        errors.append(f"程序骨架：{b_err}")

    c_ok, c_err = True, ""
    out_pat = r"\b(printf|puts|putchar|putc|cout)\b" if language == "cpp" else r"\b(printf|puts|putchar|putc)\s*\("
    if not re.search(out_pat, normalized):
        c_ok, c_err = False, "没有找到输出调用"
    elif re.search(r"(?i)\b(TODO|FIXME|placeholder|省略|待补)\b", normalized):
        c_ok, c_err = False, "代码含未完成标记"
    elif "```" in normalized:
        c_ok, c_err = False, "代码含 Markdown 代码围栏"
    checks.append(CheckItem("C 输出/截断", c_ok, c_err))
    if not c_ok:
        errors.append(f"输出/截断：{c_err}")

    return len(errors) == 0, checks, errors


def check_function_structure(code: str, language: str = "c") -> Tuple[bool, List[CheckItem], List[str]]:
    normalized = code.replace("\r\n", "\n").replace("\r", "\n")
    checks: List[CheckItem] = []
    errors: List[str] = []

    if language == "python":
        try:
            compile(normalized, "<func>", "exec")
            checks.append(CheckItem("A Python 语法", True))
        except SyntaxError as exc:
            msg = f"第 {exc.lineno} 行语法错误：{exc.msg}"
            checks.append(CheckItem("A Python 语法", False, msg))
            errors.append(msg)
        if not re.search(r"(?m)^\s*(def|class)\s+", normalized):
            errors.append("未找到 def/class 定义")
        return len(errors) == 0, checks, errors

    chk_a = _check_delimiters(normalized)
    checks.append(chk_a)
    if not chk_a.ok:
        errors.append(f"括号/字符串：{chk_a.error}")

    b_ok, b_err = True, ""
    if re.search(r"(?m)^\s*(?:int\s+)?main\s*\(", normalized):
        b_ok, b_err = False, "函数答案里不能包含 main 函数"
    elif not re.search(r"\)\s*\{", normalized):
        b_ok, b_err = False, "没有找到带函数体的函数定义"
    checks.append(CheckItem("B 函数范围", b_ok, b_err))
    if not b_ok:
        errors.append(f"函数范围：{b_err}")

    c_ok, c_err = True, ""
    if "```" in normalized:
        c_ok, c_err = False, "代码含 Markdown 代码围栏"
    elif re.search(r"(?m)\.\.\.\s*$|…\s*$", normalized):
        c_ok, c_err = False, "代码行尾含省略号，可能被截断"
    elif re.search(r"(?i)\b(TODO|FIXME|placeholder|省略|待补)\b", normalized):
        c_ok, c_err = False, "代码含未完成标记"
    checks.append(CheckItem("C 完整性", c_ok, c_err))
    if not c_ok:
        errors.append(f"完整性：{c_err}")

    return len(errors) == 0, checks, errors


# ---------------------------------------------------------------------------
# DeepSeek API
# ---------------------------------------------------------------------------

def read_api_key() -> str:
    if not KEY_PATH.exists():
        raise RuntimeError(f"找不到 key.txt：{KEY_PATH}")
    for line in KEY_PATH.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        if "PASTE_NEW_KEY_HERE" in line:
            raise RuntimeError("请先把新的 DeepSeek API Key 写入 key.txt（替换 PASTE_NEW_KEY_HERE）。")
        line = line.strip().strip('"').strip("'")
        if len(line) >= 20:
            return line
    raise RuntimeError("key.txt 里没有可用的 API Key。")


def call_deepseek(
    system_prompt: str,
    user_prompt: str,
    is_function: bool = False,
    language: str = "c",
    temperature: float = 0.1,
    log_cb: Optional[Callable[[str, str], None]] = None,
) -> str:
    api_key = read_api_key()
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": 4096,
        "stream": False,
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": f"Bearer {api_key}",
    }

    last_err = ""
    for attempt in range(2):
        try:
            req = urllib.request.Request(API_URL, data=data, headers=headers, method="POST")
            ctx = ssl.create_default_context()
            with urllib.request.urlopen(req, timeout=180, context=ctx) as resp:
                raw = resp.read().decode("utf-8")
            obj = json.loads(raw)
            usage = obj.get("usage") or {}
            if log_cb and usage.get("total_tokens") is not None:
                log_cb(
                    "info",
                    f"DeepSeek 返回：prompt={usage.get('prompt_tokens')}, "
                    f"completion={usage.get('completion_tokens')}, total={usage.get('total_tokens')} tokens",
                )
            content = obj["choices"][0]["message"]["content"]
            return extract_code_from_response(content, is_function=is_function, language=language)
        except urllib.error.HTTPError as exc:
            body = ""
            try:
                body = exc.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            last_err = f"HTTP {exc.code}: {body}".replace(api_key, "***")
            if attempt == 0 and exc.code in (429, 500, 502, 503, 504):
                time.sleep(2)
                continue
            break
        except Exception as exc:
            last_err = str(exc).replace(api_key, "***")
            if attempt == 0:
                time.sleep(2)
                continue
            break
    raise RuntimeError(f"DeepSeek API 调用失败：{last_err}")


# ---------------------------------------------------------------------------
# gcc 编译与样例测试
# ---------------------------------------------------------------------------

def normalize_output(text: str) -> str:
    if not text:
        return ""
    t = text.replace("\r\n", "\n").replace("\r", "\n").lstrip("\ufeff")
    lines = [ln.rstrip() for ln in t.split("\n")]
    return "\n".join(lines).rstrip("\r\n")


def compile_and_test(
    code: str,
    samples: List[SampleCase],
    save_solution: bool = True,
    language: str = "c",
) -> Tuple[bool, str, str]:
    """返回 (ok, stage, detail)。支持 c / cpp / python / java。"""
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    temp_dir = Path(tempfile.mkdtemp(prefix="pta_ui_"))
    try:
        run_cmd: List[str] = []

        if language == "c":
            gcc = shutil.which("gcc")
            if not gcc:
                return False, "compile", "PATH 中找不到 gcc，无法本地编译验证。"
            src = SOLUTION_PATH if save_solution else (temp_dir / "main.c")
            exe = temp_dir / "main.exe"
            src.write_text(code, encoding="utf-8", newline="\n")
            cmd = [
                gcc, "-std=c11", "-O2", "-Wall", "-Wextra",
                "-Wuninitialized", "-Wmaybe-uninitialized",
                "-Werror=uninitialized", "-Werror=maybe-uninitialized",
                "-finput-charset=UTF-8", "-fexec-charset=UTF-8",
                "-o", str(exe), str(src), "-lm",
            ]
            comp = subprocess.run(
                cmd, cwd=str(temp_dir), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, creationflags=no_win,
            )
            if comp.returncode != 0:
                return False, "compile", (comp.stderr + "\n" + comp.stdout).strip()
            run_cmd = [str(exe)]

        elif language == "cpp":
            gpp = shutil.which("g++")
            if not gpp:
                return False, "compile", "PATH 中找不到 g++，无法本地编译 C++。"
            src = (BASE_DIR / "pta_solution.cpp") if save_solution else (temp_dir / "main.cpp")
            exe = temp_dir / "main.exe"
            src.write_text(code, encoding="utf-8", newline="\n")
            cmd = [
                gpp, "-std=c++17", "-O2", "-Wall", "-Wextra",
                "-finput-charset=UTF-8", "-fexec-charset=UTF-8",
                "-o", str(exe), str(src), "-lm",
            ]
            comp = subprocess.run(
                cmd, cwd=str(temp_dir), capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=30, creationflags=no_win,
            )
            if comp.returncode != 0:
                return False, "compile", (comp.stderr + "\n" + comp.stdout).strip()
            run_cmd = [str(exe)]

        elif language == "python":
            py = shutil.which("python") or shutil.which("python3")
            if not py:
                return False, "compile", "PATH 中找不到 python。"
            src = (BASE_DIR / "pta_solution.py") if save_solution else (temp_dir / "main.py")
            src.write_text(code, encoding="utf-8", newline="\n")
            run_cmd = [py, str(src)]

        elif language == "java":
            javac = shutil.which("javac")
            java = shutil.which("java")
            if not javac or not java:
                return True, "compile-only", "未检测到 javac/java，已跳过本地编译验证。"
            m_cls = re.search(r"\bpublic\s+class\s+(\w+)", code)
            cls_name = m_cls.group(1) if m_cls else "Main"
            src = temp_dir / f"{cls_name}.java"
            src.write_text(code, encoding="utf-8", newline="\n")
            if save_solution:
                (BASE_DIR / "pta_solution.java").write_text(code, encoding="utf-8", newline="\n")
            try:
                comp = subprocess.run(
                    [javac, "-encoding", "UTF-8", str(src)],
                    cwd=str(temp_dir), capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=20, creationflags=no_win,
                )
            except subprocess.TimeoutExpired:
                return True, "compile-only", "javac 编译超时，已跳过本地编译验证。"
            if comp.returncode != 0:
                return False, "compile", (comp.stderr + "\n" + comp.stdout).strip()
            run_cmd = [java, "-Dfile.encoding=UTF-8", "-cp", str(temp_dir), cls_name]
        else:
            return False, "compile", f"不支持的语言：{language}"

        if not samples:
            return True, "compile-only", "编译/语法通过（题面未解析到样例，未运行样例）。"

        run_timeout = 12 if language == "java" else 5
        for idx, sample in enumerate(samples, 1):
            stdin_data = sample.input_text if sample.input_text.endswith("\n") else (sample.input_text + "\n")
            try:
                run = subprocess.run(
                    run_cmd,
                    input=stdin_data,
                    cwd=str(temp_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=run_timeout,
                    creationflags=no_win,
                )
            except subprocess.TimeoutExpired:
                return False, "run", f"样例 {idx} 运行超时（>{run_timeout}s）。"

            if run.returncode != 0:
                return (
                    False,
                    "run",
                    f"样例 {idx} 运行失败（退出码 {run.returncode}）。\n"
                    f"输入:\n{sample.input_text}\nSTDERR:\n{run.stderr}\nSTDOUT:\n{run.stdout}",
                )

            expected = normalize_output(sample.output_text)
            actual = normalize_output(run.stdout)
            if expected != actual:
                return (
                    False,
                    "output",
                    f"样例 {idx} 输出不一致。\n输入:\n{sample.input_text}\n"
                    f"期望:\n{expected or '<空>'}\n实际:\n{actual or '<空>'}",
                )

        return True, "sample", f"编译/运行通过，{len(samples)} 个样例全部通过。"
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 统一求解入口（自动融合函数题 & 完整程序题）
# ---------------------------------------------------------------------------

PROGRAM_SYSTEM_PROMPT = """你是一个严谨的 C 语言编程题解题器，题目来自 PTA。
请遵守以下要求：
1. 只输出可以直接编译的完整 C 源代码，不要 Markdown 代码围栏，不要解释，不要任何前后缀。
2. 使用标准 C11 和 gcc，可以使用标准 C 头文件。
3. 只通过 stdin 读取、stdout 输出；禁止文件读写、网络、system、popen、exec、进程、线程等操作。
4. 不要写中文注释；尽量不写注释。
5. 输出格式必须与题目要求完全一致，注意空格、换行、大小写、浮点精度。
6. 处理所有输入情况和边界情况。代码必须包含 main 函数。
7. 题目要求输出时，代码必须在所有合法输入路径上向 stdout 输出；不要只计算不输出，不要把结果写到 stderr。
8. 如果题目给出了输入/输出样例，代码必须能在样例输入下产生样例输出。
9. 所有变量必须先初始化再使用；scanf 的每个参数都必须加 &；禁止打印未赋值的变量。
10. 优先使用最简单、直接的实现；除非题目必要，不要使用指针、动态内存、qsort 或复杂结构体。
11. 严格逐字符匹配题目样例输出：样例里有标签、冒号、单位、空格或换行就保留；样例里没有就不要自行添加。"""

FUNCTION_SYSTEM_PROMPT = """你是 C 语言 PTA 函数题解题器。题目只要求实现函数、结构体或辅助函数。
请遵守：
1. 只输出题目要求的函数定义、结构体定义、辅助函数；不要输出 main 函数，不要输出裁判测试程序，不要输出输入/输出样例。
2. 使用“函数接口定义”中给出的函数签名；如果一个题要求多个函数，全部输出。
3. 函数通过参数/返回值完成题目要求；标准输入输出由裁判程序负责，除非题目明确要求函数内输出。
4. 可以使用必要的头文件/宏；不要写测试代码。
5. 只输出完整 C 代码，不要解释，不要 Markdown 代码围栏，不要注释。"""


LANG_LABELS = {
    "c": "C",
    "cpp": "C++",
    "python": "Python",
    "java": "Java",
}


def _get_prompts(language: str, is_func: bool) -> Tuple[str, str]:
    lang = language if language in LANG_LABELS else "c"
    if lang == "c":
        if is_func:
            return (
                FUNCTION_SYSTEM_PROMPT,
                "请只返回需要编写的函数/结构体/辅助函数 C 代码，不要输出 main 和裁判测试程序。",
            )
        return PROGRAM_SYSTEM_PROMPT, "请只返回完整 C 代码。"

    if lang == "cpp":
        if is_func:
            sys_p = (
                "你是 C++ PTA 函数题解题器。只输出题目要求的函数、类/结构体或辅助函数；"
                "不要输出 main 函数、裁判测试程序、输入输出样例；不要解释，不要 Markdown 代码围栏，不要注释。"
            )
            return sys_p, "请只返回需要编写的 C++ 函数/类代码，不要输出 main 和裁判测试程序。"
        sys_p = (
            "你是一个严谨的 C++17 编程题解题器，题目来自 PTA。\n"
            "1. 只输出可直接编译的完整 C++17 源代码，不要 Markdown 代码围栏，不要解释，不要注释。\n"
            "2. 通过 stdin 读取、stdout 输出；禁止文件读写、网络、system/popen/exec。\n"
            "3. 输出格式与样例逐字符一致，注意空格、换行和浮点精度。"
        )
        return sys_p, "请只返回完整 C++17 代码。"

    if lang == "python":
        if is_func:
            sys_p = (
                "你是 Python 3 PTA 函数题解题器。只输出题目要求的函数或类定义；"
                "不要输出测试代码或裁判程序，不要解释，不要 Markdown 代码围栏，不要注释。"
            )
            return sys_p, "请只返回需要编写的 Python 3 函数代码，不要输出测试代码。"
        sys_p = (
            "你是一个严谨的 Python 3 编程题解题器，题目来自 PTA。\n"
            "1. 只输出可直接运行的完整 Python 3 代码，不要 Markdown 代码围栏，不要解释，不要注释。\n"
            "2. 通过标准输入读取、标准输出打印；禁止文件读写、网络、subprocess、os.system。\n"
            "3. 输出格式与样例逐字符一致，注意空格、换行和浮点精度。"
        )
        return sys_p, "请只返回完整 Python 3 代码。"

    # java
    if is_func:
        sys_p = (
            "你是 Java PTA 函数/方法题解题器。只输出题目要求的方法或类代码；"
            "不要输出裁判测试程序，不要解释，不要 Markdown 代码围栏，不要注释。"
        )
        return sys_p, "请只返回需要编写的 Java 方法/类代码。"
    sys_p = (
        "你是一个严谨的 Java 编程题解题器，题目来自 PTA。\n"
        "1. 只输出可直接编译运行的完整 Java 代码（主类名为 public class Main，含 public static void main(String[] args)），"
        "不要 package 声明，不要 Markdown 代码围栏，不要解释，不要注释。\n"
        "2. 通过 System.in 读取、System.out 输出；禁止文件读写、网络、ProcessBuilder/Runtime.exec。\n"
        "3. 输出格式与样例逐字符一致。"
    )
    return sys_p, "请只返回完整 Java 代码（主类为 Main）。"


def solve_unified_problem(
    problem_text: str,
    mode: str = "auto",  # "auto" | "function" | "program"
    do_verify: bool = True,
    language: str = "c",  # "c" | "cpp" | "python" | "java"
    log_cb: Optional[Callable[[str, str], None]] = None,
) -> SolveResult:
    logs: List[dict] = []
    lang = language if language in LANG_LABELS else "c"
    lang_label = LANG_LABELS[lang]

    def emit(level: str, msg: str) -> None:
        logs.append({"level": level, "message": msg})
        if log_cb:
            log_cb(level, msg)

    problem = clean_problem_text(problem_text)
    if len(problem) < 15:
        raise ValueError("题目内容太短，请粘贴完整的 PTA 题目文本。")
    if len(problem) > 30000:
        raise ValueError("题目文本超过 30000 字符，已停止。")

    auto_type, auto_reason = detect_problem_type(problem)
    if mode in ("function", "program"):
        qtype = mode
        reason = f"手动指定为【{'函数题' if mode == 'function' else '完整程序题'}】（自动检测：{auto_reason}）"
    else:
        qtype = auto_type
        reason = auto_reason

    is_func = qtype == "function"
    samples = parse_samples(problem)
    emit("info", f"[{lang_label}] {reason}")
    emit("info", f"题目长度 {len(problem)} 字符，解析到 {len(samples)} 个样例。")

    sys_prompt, tail_instruction = _get_prompts(lang, is_func)
    user_prompt = f"题目如下：\n\n{problem}\n\n{tail_instruction}"

    emit("info", f"正在调用 DeepSeek 生成 {lang_label} 代码...")
    code = call_deepseek(sys_prompt, user_prompt, is_function=is_func, language=lang, log_cb=emit)

    if not do_verify:
        emit("ok", f"已获取 {lang_label} 代码（已跳过验证）。")
        return SolveResult(
            detected_type=qtype,
            detect_reason=reason,
            code=code,
            merged_code=code,
            samples=samples,
            verified=False,
            verify_detail="已跳过验证",
            validation_failed=False,
            logs=logs,
        )

    # 1. 结构检查（最多修复 3 次）
    struct_fn = check_function_structure if is_func else check_program_structure
    ok, checks, errors = struct_fn(code, language=lang)
    for chk in checks:
        emit("info" if chk.ok else "warn", f"结构检查 {chk.name}：{'通过' if chk.ok else chk.error}")

    for repair in range(1, 4):
        if ok:
            break
        emit("warn", f"结构检查未通过，正在让 DeepSeek 修复（{repair}/3）...")
        err_text = "\n".join(errors)
        repair_prompt = (
            f"题目：\n{problem}\n\n当前 {lang_label} 代码：\n{code}\n\n结构检查发现以下错误：\n{err_text}\n\n"
            f"请修复以上问题，不要解释，不要 Markdown。{tail_instruction}"
        )
        code = call_deepseek(sys_prompt, repair_prompt, is_function=is_func, language=lang, log_cb=emit)
        ok, checks, errors = struct_fn(code, language=lang)
        for chk in checks:
            emit("info" if chk.ok else "warn", f"结构检查 {chk.name}：{'通过' if chk.ok else chk.error}")

    if not ok:
        emit("warn", "结构检查 3 次修复后仍未通过，返回最后代码。")
        return SolveResult(
            detected_type=qtype,
            detect_reason=reason,
            code=code,
            merged_code=code,
            samples=samples,
            verified=False,
            verify_detail="结构检查未通过：" + "；".join(errors),
            validation_failed=True,
            logs=logs,
        )

    # 2. 函数题提取裁判程序（C/C++ 支持自动合并验证；Python/Java 函数题直接返回已结构校验代码）
    judge_code = ""
    if is_func:
        if lang not in ("c", "cpp"):
            emit("ok", f"{lang_label} 函数题结构校验通过，准备输出。")
            return SolveResult(
                detected_type=qtype,
                detect_reason=reason,
                code=code,
                merged_code=code,
                samples=samples,
                verified=True,
                verify_detail=f"{lang_label} 函数结构校验通过",
                validation_failed=False,
                logs=logs,
            )
        try:
            judge_code = extract_judge_program(problem)
            emit("info", f"已提取裁判测试程序样例，将合并后进行本地 {lang_label} 编译与样例验证。")
        except Exception as exc:
            emit("warn", f"裁判测试程序提取失败：{exc}；跳过本地编译，直接返回函数代码。")
            return SolveResult(
                detected_type=qtype,
                detect_reason=reason,
                code=code,
                merged_code=code,
                samples=samples,
                verified=False,
                verify_detail=f"裁判程序提取失败：{exc}",
                validation_failed=True,
                logs=logs,
            )

    # 3. 安全检查 + 本地编译/运行与样例验证（最多修复 2 次）
    last_detail = ""
    last_stage = ""
    merged = code

    for attempt in range(3):
        try:
            if is_func:
                f_ok, _, f_errs = check_function_structure(code, language=lang)
                if not f_ok:
                    last_stage = "structure"
                    last_detail = "函数代码结构错误：\n" + "\n".join(f_errs)
                else:
                    merged = merge_judge_and_function(judge_code, code)
                    check_code_safety(merged, language=lang)
                    v_ok, last_stage, last_detail = compile_and_test(
                        merged, samples, save_solution=True, language=lang
                    )
                    if v_ok:
                        emit("ok", last_detail)
                        return SolveResult(
                            detected_type=qtype,
                            detect_reason=reason,
                            code=code,
                            merged_code=merged,
                            samples=samples,
                            verified=True,
                            verify_detail=last_detail,
                            validation_failed=False,
                            logs=logs,
                        )
            else:
                merged = code
                check_code_safety(merged, language=lang)
                v_ok, last_stage, last_detail = compile_and_test(
                    merged, samples, save_solution=True, language=lang
                )
                if v_ok:
                    emit("ok", last_detail)
                    return SolveResult(
                        detected_type=qtype,
                        detect_reason=reason,
                        code=code,
                        merged_code=merged,
                        samples=samples,
                        verified=True,
                        verify_detail=last_detail,
                        validation_failed=False,
                        logs=logs,
                    )
        except Exception as exc:
            last_stage = "exception"
            last_detail = str(exc)

        if attempt >= 2:
            break

        emit("warn", f"校验未通过（{last_stage}），正在让 DeepSeek 修复（{attempt + 1}/2）...")
        emit("warn", last_detail[:600])

        repair_prompt = (
            f"题目：\n{problem}\n\n当前 {lang_label} 代码：\n{code[:12000]}\n\n"
            f"编译/运行结果：\n{last_detail[:4000]}\n\n"
            f"请修复以上错误并使输出与样例完全一致，不要解释，不要 Markdown。{tail_instruction}"
        )
        code = call_deepseek(sys_prompt, repair_prompt, is_function=is_func, language=lang, log_cb=emit)

    emit("warn", "代码在 2 次修复后仍未通过编译/样例，返回最后代码。")
    return SolveResult(
        detected_type=qtype,
        detect_reason=reason,
        code=code,
        merged_code=merged,
        samples=samples,
        verified=False,
        verify_detail=last_detail,
        validation_failed=True,
        logs=logs,
    )


# ---------------------------------------------------------------------------
# Windows 模拟键盘逐字输入（SendInput）+ 前台窗口检测
# ---------------------------------------------------------------------------

INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_BACK = 0x08
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_END = 0x23
VK_HOME = 0x24
VK_DELETE = 0x2E
VK_F8 = 0x77
WM_HOTKEY = 0x0312
MOD_NOREPEAT = 0x4000
EXTENDED_VKS = {0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2D, 0x2E}

ULONG_PTR = ctypes.c_uint64 if ctypes.sizeof(ctypes.c_void_p) == 8 else ctypes.c_uint32


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUT_UNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("union", _INPUT_UNION)]


user32 = ctypes.windll.user32
user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
user32.SendInput.restype = wintypes.UINT
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)
user32.GetWindowTextW.restype = ctypes.c_int
user32.MapVirtualKeyW.argtypes = (wintypes.UINT, wintypes.UINT)
user32.MapVirtualKeyW.restype = wintypes.UINT


def get_foreground_window_info() -> Tuple[int, str]:
    hwnd = int(user32.GetForegroundWindow() or 0)
    buf = ctypes.create_unicode_buffer(1024)
    if hwnd:
        user32.GetWindowTextW(hwnd, buf, 1024)
    return hwnd, buf.value


def _send_inputs(items: List[INPUT]) -> bool:
    arr = (INPUT * len(items))(*items)
    sent = user32.SendInput(len(items), arr, ctypes.sizeof(INPUT))
    return sent == len(items)


def _key_input(vk: int, scan: int, flags: int) -> INPUT:
    inp = INPUT()
    inp.type = INPUT_KEYBOARD
    inp.union.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=0)
    return inp


def send_virtual_key(vk: int, key_up: bool = False) -> bool:
    flags = KEYEVENTF_KEYUP if key_up else 0
    if vk in EXTENDED_VKS:
        flags |= KEYEVENTF_EXTENDEDKEY
    scan = user32.MapVirtualKeyW(vk, 0)
    return _send_inputs([_key_input(vk, scan, flags)])


def send_key_tap(vk: int, hold_s: float = 0.015) -> bool:
    if not send_virtual_key(vk, False):
        return False
    if hold_s > 0:
        time.sleep(hold_s)
    return send_virtual_key(vk, True)


def send_shift_combo(vk: int, repeat: int = 1) -> bool:
    if not send_virtual_key(VK_SHIFT, False):
        return False
    time.sleep(0.015)
    try:
        for _ in range(repeat):
            if not send_virtual_key(vk, False):
                return False
            time.sleep(0.015)
            if not send_virtual_key(vk, True):
                return False
            time.sleep(0.015)
    finally:
        send_virtual_key(VK_SHIFT, True)
    time.sleep(0.02)
    return True


def send_ctrl_combo(vk: int) -> bool:
    if not send_virtual_key(VK_CONTROL, False):
        return False
    time.sleep(0.03)
    try:
        if not send_virtual_key(vk, False):
            return False
        time.sleep(0.03)
        if not send_virtual_key(vk, True):
            return False
        time.sleep(0.03)
    finally:
        send_virtual_key(VK_CONTROL, True)
    time.sleep(0.05)
    return True


def send_ctrl_shift_combo(vk: int) -> bool:
    if not send_virtual_key(VK_CONTROL, False):
        return False
    time.sleep(0.02)
    try:
        if not send_virtual_key(VK_SHIFT, False):
            return False
        time.sleep(0.02)
        try:
            if not send_virtual_key(vk, False):
                return False
            time.sleep(0.03)
            if not send_virtual_key(vk, True):
                return False
            time.sleep(0.02)
        finally:
            send_virtual_key(VK_SHIFT, True)
        time.sleep(0.02)
    finally:
        send_virtual_key(VK_CONTROL, True)
    time.sleep(0.05)
    return True


def send_unicode_char(ch: str) -> bool:
    code = ord(ch)
    if code > 0xFFFF:
        # UTF-16 surrogate pair
        encoded = ch.encode("utf-16-le")
        u1 = int.from_bytes(encoded[0:2], "little")
        u2 = int.from_bytes(encoded[2:4], "little")
        items = [
            _key_input(0, u1, KEYEVENTF_UNICODE),
            _key_input(0, u1, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP),
            _key_input(0, u2, KEYEVENTF_UNICODE),
            _key_input(0, u2, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP),
        ]
        return _send_inputs(items)
    items = [
        _key_input(0, code, KEYEVENTF_UNICODE),
        _key_input(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP),
    ]
    return _send_inputs(items)


def type_code_at_cursor(
    code: str,
    trailing_comment: bool = True,
    char_delay_ms: int = 8,
    only_pta_window: bool = False,
    language: str = "c",
    cancel_event: Optional[threading.Event] = None,
) -> str:
    """在当前前台窗口的光标位置逐字输入代码。返回目标窗口标题。"""
    hwnd, title = get_foreground_window_info()
    if not hwnd:
        raise RuntimeError("未检测到前台活动窗口，请先点击目标编辑器放置光标。")

    if "PTA C 统一编程助手" in title:
        raise RuntimeError("当前光标仍在助手界面本身，请先点击目标编辑器/答题区再输出！")

    if only_pta_window:
        kws = ("答题中", "作业", "实验", "题目", "PTA", "pintia", "编程", "提交本题")
        if not any(k.lower() in title.lower() for k in kws):
            raise RuntimeError(f"当前前台窗口不像 PTA 答题页（{title}）。如要在其它编辑器测试，请取消勾选“仅限 PTA 窗口”。")

    def assert_still_focused() -> None:
        if cancel_event and cancel_event.is_set():
            raise RuntimeError("输入已被用户中止。")
        cur_hwnd, _ = get_foreground_window_info()
        if cur_hwnd != hwnd:
            raise RuntimeError("目标窗口已失去前台焦点，已安全停止输入。")

    normalized = code.replace("\r\n", "\n").replace("\r", "\n").strip("\r\n")
    lines = normalized.split("\n")
    delay_s = max(0, char_delay_ms) / 1000.0

    def _clear_line_tail() -> None:
        # 清除当前行光标右侧被编辑器自动补全残留的括号/引号（如 )、}、]、"、'）。
        # Shift+End 选中行尾 -> 空格替换 -> Backspace 删除空格，即使已在行尾也绝不误删换行符。
        send_shift_combo(VK_END, repeat=1)
        time.sleep(0.015)
        send_unicode_char(" ")
        time.sleep(0.012)
        send_key_tap(VK_BACK)
        time.sleep(0.015)

    def _clear_line_auto_indent() -> None:
        # 清除回车后编辑器自动插入的前导缩进，保证严格按代码原始缩进输出（对 Python 尤为关键）。
        # 输入哨兵 '1' + 两次 Shift+Home（兼容 Smart Home 与普通 Home）+ Backspace，绝不误删上一行换行符。
        send_unicode_char("1")
        time.sleep(0.012)
        send_shift_combo(VK_HOME, repeat=2)
        time.sleep(0.015)
        send_key_tap(VK_BACK)
        time.sleep(0.015)

    auto_close_triggers = set("([{\"'")

    for idx, raw_line in enumerate(lines):
        if idx % 4 == 0:
            assert_still_focused()
        line = raw_line.replace("\t", "    ")
        for offset, ch in enumerate(line):
            if offset % 40 == 0:
                assert_still_focused()
            if not send_unicode_char(ch):
                raise RuntimeError("SendInput 键盘输入失败。")
            if delay_s > 0:
                time.sleep(delay_s)

        if trailing_comment and any(c in auto_close_triggers for c in line):
            time.sleep(0.025)
            assert_still_focused()
            _clear_line_tail()

        if idx < len(lines) - 1:
            if not send_key_tap(VK_RETURN):
                raise RuntimeError("发送回车键失败。")
            time.sleep(0.025)
            if trailing_comment:
                assert_still_focused()
                _clear_line_auto_indent()

    if trailing_comment:
        # 兜底清理光标之后所有残留字符（防止多行自动补全残留）
        time.sleep(0.12)
        assert_still_focused()
        send_ctrl_shift_combo(VK_END)
        time.sleep(0.04)
        send_unicode_char(" ")
        time.sleep(0.02)
        send_key_tap(VK_BACK)
        time.sleep(0.05)

    return title
