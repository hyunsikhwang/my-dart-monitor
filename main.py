import io
import json
import os
import random
import re
import sys
import time
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from bs4 import BeautifulSoup
from urllib3.exceptions import MaxRetryError, NewConnectionError

DART_API_KEY = os.environ.get("DART_API_KEY")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

DATA_DIR = "data"
COMPANIES_FILE = os.path.join(DATA_DIR, "companies.txt")
CORP_CODE_FILE = os.path.join(DATA_DIR, "corp_codes.xml")
STATE_FILE = os.path.join(DATA_DIR, "latest_filings.json")
EXCLUDED_REPORT_PATTERNS_FILE = os.path.join(DATA_DIR, "excluded_report_patterns.txt")
DART_BASE = "https://opendart.fss.or.kr/api/"
REQUEST_TIMEOUT = (8, 25)
MAX_ATTEMPTS = 3
# Extend only DART GET connection timeouts; Telegram POST behavior is unchanged.
DART_CONNECT_TIMEOUTS = (8, 15, 25)
DART_RECOVERY_DELAY = 45
DART_RECOVERY_CODES = {"CONNECT_TIMEOUT", "READ_TIMEOUT", "CONNECTION_ERROR", "TLS_ERROR", "HTTP_500", "HTTP_502", "HTTP_503", "HTTP_504", "DART_800", "DART_900"}
DART_STATUS = {
    "010": "등록되지 않은 인증키", "011": "사용 중지된 인증키",
    "012": "접근 불가 IP", "013": "조회 데이터 없음", "014": "파일 없음",
    "020": "API 요청 한도 초과", "021": "조회 가능 회사 수 초과",
    "100": "잘못된 요청 필드", "101": "부적절한 접근",
    "800": "DART 시스템 점검", "900": "DART 미정의 오류",
    "901": "인증키 사용 불가 (개인정보 보유기간 만료)",
}


def safe(value):
    text = str(value)
    for secret in (DART_API_KEY, OPENROUTER_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID):
        if secret:
            text = text.replace(secret, "[REDACTED]")
    text = re.sub(r"(?i)(crtfc_key|api_key|token|authorization)=([^&\s]+)", r"\1=[REDACTED]", text)
    text = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot[REDACTED]", text)
    return text.replace("\r", " ").replace("\n", " ")[:600]


class MonitorError(Exception):
    def __init__(self, stage, code, detail, *, retryable=False, global_failure=False):
        self.stage = stage
        self.code = code
        self.detail = safe(detail)
        self.retryable = retryable
        self.global_failure = global_failure
        super().__init__(f"{stage} | {code} | {self.detail}")


def dart_status_error(stage, status):
    return MonitorError(stage, f"DART_{status}", DART_STATUS.get(status, "알 수 없는 DART 상태 코드"),
                        retryable=status in {"800", "900"},
                        global_failure=status in {"010", "011", "012", "020", "800", "901"})


def transport_error(stage, exc):
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        code, detail = "CONNECT_TIMEOUT", "서버 연결 시간 초과"
    elif isinstance(exc, requests.exceptions.ReadTimeout):
        code, detail = "READ_TIMEOUT", "서버 응답 읽기 시간 초과"
    elif isinstance(exc, requests.exceptions.SSLError):
        code, detail = "TLS_ERROR", "TLS/SSL 연결 실패"
    elif isinstance(exc, requests.exceptions.ConnectionError):
        code, detail = "CONNECTION_ERROR", "네트워크 연결 실패"
        # URL에 인증키가 포함될 수 있으므로 원문 예외 대신 알려진 원인만 표시
        if "refused" in str(exc).lower():
            detail += " (connection refused)"
        elif "timed out" in str(exc).lower():
            detail += " (timed out)"
        elif "resolve" in str(exc).lower() or "name resolution" in str(exc).lower():
            detail += " (DNS resolution)"
    else:
        code, detail = type(exc).__name__, "HTTP 요청 실패"
    return MonitorError(stage, code, detail, retryable=True)


def ensure_http(response, stage):
    status = response.status_code
    if not 200 <= status < 300:
        raise MonitorError(stage, f"HTTP_{status}", f"HTTP 응답 코드 {status}",
                           retryable=status in {408, 429} or 500 <= status < 600,
                           global_failure=status in {401, 403, 429})


def dart_call(endpoint, params, parser, stage):
    """네트워크/5xx/점검 오류만 제한 시간과 백오프로 재시도."""
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = requests.get(DART_BASE + endpoint, params={**params, "crtfc_key": DART_API_KEY},
                                    timeout=(DART_CONNECT_TIMEOUTS[attempt - 1], REQUEST_TIMEOUT[1]))
            ensure_http(response, stage)
            return parser(response)
        except requests.exceptions.RequestException as exc:
            error = transport_error(stage, exc)
        except MonitorError as exc:
            error = exc
        if not error.retryable or attempt == MAX_ATTEMPTS:
            raise MonitorError(error.stage, error.code,
                               f"{error.detail}; 시도 {attempt}/{MAX_ATTEMPTS}",
                               retryable=error.retryable, global_failure=error.global_failure) from None
        delay = 2 ** attempt + random.uniform(0, 1)
        print(f"재시도 {attempt}/{MAX_ATTEMPTS}: {error} ({delay:.1f}초 후)", flush=True)
        time.sleep(delay)


def parse_zip(response, stage):
    try:
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            xml_files = [name for name in archive.namelist() if name.lower().endswith(".xml")]
            if not xml_files:
                raise MonitorError(stage, "ZIP_NO_XML", "압축 파일에 XML 문서 없음")
            return archive.read(xml_files[0])
    except zipfile.BadZipFile:
        try:
            status = ET.fromstring(response.content).findtext("status")
        except ET.ParseError:
            status = None
        if status:
            raise dart_status_error(stage, status) from None
        raise MonitorError(stage, "INVALID_ZIP", "DART 응답이 ZIP 또는 오류 XML 형식이 아님",
                           retryable=True) from None


def atomic_write(path, data):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temp = target.with_name(target.name + ".tmp")
    temp.write_bytes(data)
    os.replace(temp, target)


def update_corp_code_file():
    stage = "DART 고유번호 갱신"
    data = dart_call("corpCode.xml", {}, lambda r: parse_zip(r, stage), stage)
    try:
        root = ET.fromstring(data)
        if not root.findall("list"):
            raise ValueError("회사 목록 없음")
    except (ET.ParseError, ValueError):
        raise MonitorError(stage, "INVALID_XML", "고유번호 XML 구조 검증 실패") from None
    atomic_write(CORP_CODE_FILE, data)
    print("고유번호 파일 업데이트 완료.", flush=True)


def get_corp_code_from_file(target_corp_name):
    root = ET.parse(CORP_CODE_FILE).getroot()
    for corp in root.findall("list"):
        if (corp.findtext("corp_name") or "").strip() == target_corp_name and (corp.findtext("stock_code") or "").strip():
            return (corp.findtext("corp_code") or "").strip()
    return None


def load_excluded_report_patterns(file_path):
    if not os.path.exists(file_path):
        return []
    patterns = []
    with open(file_path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if line and not line.startswith("#"):
                try:
                    patterns.append(re.compile(line))
                except re.error as exc:
                    raise MonitorError("제외 패턴", "INVALID_REGEX", safe(exc)) from None
    return patterns


def is_excluded_report(report_name, patterns):
    return any(pattern.search(report_name) for pattern in patterns)


def clean_html_for_ai(html_content):
    soup = BeautifulSoup(html_content, "html.parser")
    for tag in soup(["script", "style", "head", "meta", "noscript"]):
        tag.extract()
    return "\n".join(line.strip() for line in soup.get_text(separator="\n").splitlines() if line.strip())


def fetch_and_extract_dart_content(crtfc_key, rcept_no):
    stage = "DART 공시 원문"
    try:
        data = dart_call("document.xml", {"rcept_no": rcept_no}, lambda r: parse_zip(r, stage), stage)
        return clean_html_for_ai(data.decode("utf-8", errors="replace"))
    except MonitorError as error:
        if error.code != "DART_014":
            raise
        # 014: API에 첨부 원문이 없는 경우 기존 HTML 뷰어 대체 경로를 유지
        try:
            res = requests.get("https://dart.fss.or.kr/dsaf001/main.do",
                               params={"rcpNo": rcept_no}, timeout=REQUEST_TIMEOUT)
            ensure_http(res, stage)
            match = re.search(r"""viewDoc\(['"](\d+)['"]\s*,\s*['"](\d+)['"]""", res.text)
            if not match:
                raise MonitorError(stage, "HTML_VIEWER_NOT_FOUND", "HTML 뷰어 문서 번호 없음")
            viewer = requests.get("https://dart.fss.or.kr/report/viewer.do",
                                  params={"rcpNo": match[1], "dcmNo": match[2], "eleId": 0,
                                          "offset": 0, "length": 0, "dtd": "HTML"}, timeout=REQUEST_TIMEOUT)
            ensure_http(viewer, stage)
            text = clean_html_for_ai(viewer.text)
            if len(text) < 50:
                raise MonitorError(stage, "HTML_EMPTY", "HTML 대체 원문 내용 부족")
            return text
        except requests.exceptions.RequestException as exc:
            fallback = transport_error(stage, exc)
        except MonitorError as exc:
            fallback = exc
        raise MonitorError(stage, "DART_014", f"첨부 원문 없음; HTML 대체 실패: {fallback.code} {fallback.detail}") from None


def parse_list(response):
    stage = "DART 공시 목록"
    try:
        data = response.json()
    except ValueError:
        raise MonitorError(stage, "INVALID_JSON", "DART 응답 JSON 해석 실패", retryable=True) from None
    if not isinstance(data, dict):
        raise MonitorError(stage, "INVALID_JSON", "DART JSON 객체가 아님", retryable=True)
    status = data.get("status")
    if status == "013":
        return {"list": [], "total_page": 1}
    if status != "000":
        raise dart_status_error(stage, status or "UNKNOWN")
    rows = data.get("list")
    if not isinstance(rows, list) or any(not isinstance(row, dict) or
        not re.fullmatch(r"\d{14}", str(row.get("rcept_no", ""))) or
        any(key not in row for key in ("corp_name", "report_nm", "flr_nm", "rcept_dt")) for row in rows):
        raise MonitorError(stage, "INVALID_LIST", "정상 코드이나 공시 목록 구조 오류")
    try:
        pages = int(data.get("total_page", 1))
        if pages < 0:
            raise ValueError()
    except (TypeError, ValueError):
        raise MonitorError(stage, "INVALID_PAGINATION", "페이지 수 응답 오류") from None
    return {"list": rows, "total_page": pages}


def get_recent_filings(corp_code):
    end = datetime.now(ZoneInfo("Asia/Seoul"))
    start = end - timedelta(days=7)
    params = {"corp_code": corp_code, "bgn_de": start.strftime("%Y%m%d"),
              "end_de": end.strftime("%Y%m%d"), "page_count": 100}
    page = 1
    rows = []
    while True:
        data = dart_call("list.json", {**params, "page_no": page}, parse_list, "DART 공시 목록")
        rows.extend(data["list"])
        if page >= data["total_page"]:
            break
        page += 1
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["rcept_no"] = df["rcept_no"].astype(str)
    return df.drop_duplicates("rcept_no").sort_values("rcept_no")


def analyze_content(row):
    raw_content = fetch_and_extract_dart_content(DART_API_KEY, row["rcept_no"])
    if not raw_content or len(raw_content) < 50:
        raise MonitorError("DART 공시 원문", "INSUFFICIENT_CONTENT", "분석 가능한 본문 내용 부족")
    # 2. 텍스트 길이 제한
    max_length = 100000
    if len(raw_content) > max_length:
        content_to_analyze = raw_content[:max_length] + "\n...(내용이 너무 길어 생략됨)"
    else:
        content_to_analyze = raw_content

    # 3. 프롬프트 구성
    link = f"http://dart.fss.or.kr/dsaf001/main.do?rcpNo={row['rcept_no']}"
    
    prompt_text = (
        f"[공시 정보]\n"
        f"제목: {row['report_nm']}\n"
        f"회사명: {row['corp_name']}\n"
        f"제출인: {row['flr_nm']}\n"
        f"링크: {link}\n\n"
        f"공시 본문 내용:\n"
        f"{content_to_analyze}\n\n"
    )

    try:
        from openai import OpenAI
        client = OpenAI(base_url="https://openrouter.ai/api/v1", api_key=OPENROUTER_API_KEY,
                        timeout=45.0, max_retries=2)
        completion = client.chat.completions.create(
            extra_headers={"HTTP-Referer": "https://github.com", "X-Title": "DartBot"},
            model="deepseek/deepseek-v4-flash",
            messages=[
            {
                "role": "system",
                "content": (
                    "당신은 주식 시장 금융 전문가입니다. 위 공시 내용을 분석하여 다음을 수행하세요:"
                    "1. 이 공시의 핵심 내용을 3개의 bullet point로 명확하게 요약하세요."
                    "2. 이 내용이 주가에 미칠 영향(호재/악재/중립 중 택 1)을 판단하고 그 이유를 한 문장으로 설명하세요."
                    "3. 투자자가 유의해야 할 리스크나 특이사항이 있다면 언급하세요."
                    "4. 답변은 한국어로 작성하세요."
                    "5. Telegram 메시지 형식에 맞게 마크다운 문법을 사용하세요."
                    "6. 답변은 아래의 형식을 엄격히 따르세요:\n"
                    "- 주가 영향: [0점(악재)부터 10점(호재) 사이의 점수를 특수문자 기호(빈 네모(□), 꽉 찬 네모(■))로 표시하세요. 모두 합쳐서 10개이고, 점수에 따라 왼쪽부터 꽉 찬 네모를 채웁니다.] - 이유\n"
                    "- 핵심 요약:\n  • 요약1\n  • 요약2\n  • 요약3\n"
                    "- 유의사항: 내용\n"
                )
            },
            {
                "role": "user",
                "content": prompt_text
            }]
        )
        

        result = completion.choices[0].message.content if completion and completion.choices else None
        if not isinstance(result, str) or not result.strip():
            raise MonitorError("OpenRouter AI 분석", "EMPTY_RESPONSE", "AI 모델 응답 없음")
        return result
    except MonitorError:
        raise
    except Exception as exc:
        status = getattr(exc, "status_code", None)
        code = f"HTTP_{status}" if status else type(exc).__name__
        reasons = {401: "API 인증 실패", 402: "크레딧 부족", 403: "접근 권한 없음",
                   404: "모델 또는 API 경로 없음", 429: "요청 제한", 500: "서버 내부 오류",
                   502: "업스트림 오류", 503: "서비스 불가"}
        raise MonitorError("OpenRouter AI 분석", code,
                           reasons.get(status, "AI API 요청 실패") + f" ({type(exc).__name__})") from None


def send_telegram(message, markdown=True):
    stage = "Telegram 전송"
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    if len(message) > 3900:
        message = message[:3850] + "\n… (길이 제한, 원문 링크 참조)"
    payload = {"chat_id": TELEGRAM_CHAT_ID, "text": message}
    if markdown:
        payload["parse_mode"] = "Markdown"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = requests.post(url, data=payload, timeout=REQUEST_TIMEOUT)
        except requests.exceptions.RequestException as exc:
            error = transport_error(stage, exc)
            cause = exc.args[0] if exc.args else None
            # 연결을 열지 못한 경우에만 재시도한다. 응답이 유실되면 이미 전송됐을 수 있다.
            failed_to_connect = isinstance(exc, requests.exceptions.ConnectTimeout) or (
                isinstance(exc, requests.exceptions.ConnectionError)
                and isinstance(cause, MaxRetryError)
                and isinstance(cause.reason, NewConnectionError)
            )
            if not failed_to_connect or attempt == MAX_ATTEMPTS:
                raise MonitorError(stage, error.code,
                                   f"{error.detail}; 시도 {attempt}/{MAX_ATTEMPTS}") from None
            delay = 2 ** attempt + random.uniform(0, 1)
            print(f"재시도 {attempt}/{MAX_ATTEMPTS}: {error} ({delay:.1f}초 후)", flush=True)
            time.sleep(delay)
            continue
        try:
            data = response.json()
        except ValueError:
            data = {}
        if response.status_code == 200 and data.get("ok") is True:
            return
        status = data.get("error_code", response.status_code)
        description = safe(data.get("description", "Telegram 응답 오류"))
        if status == 400 and "parse" in description.lower() and "parse_mode" in payload:
            payload.pop("parse_mode")
            continue
        if status == 429 and attempt < MAX_ATTEMPTS:
            try:
                wait = min(30, max(1, int(data.get("parameters", {}).get("retry_after", 2))))
            except (ValueError, TypeError):
                wait = 2
            time.sleep(wait)
            continue
        raise MonitorError(stage, f"HTTP_{status}", description) from None
    raise MonitorError(stage, "RETRY_EXHAUSTED", "Telegram 재시도 소진")


def report_error(errors, company, error, receipt=None):
    if not isinstance(error, MonitorError):
        error = MonitorError("프로그램 실행", type(error).__name__, safe(error))
    line = f"{company} | {error}"
    if receipt:
        line += f" | 접수번호 {receipt}"
    errors.append(line)
    print("DART_MONITOR_ERROR: " + line, flush=True)


def write_summary(errors, checked, total):
    result = f"확인 완료 기업: {checked}/{total}; 오류: {len(errors)}"
    print("DART_MONITOR_SUMMARY: " + result, flush=True)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as f:
            f.write("### DART Monitor\n\n" + result + "\n\n")
            for error in errors:
                f.write("- " + error.replace("<", "&lt;").replace(">", "&gt;") + "\n")


def main():
    for key in ("DART_API_KEY", "OPENROUTER_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        if not os.environ.get(key):
            raise MonitorError("설정 확인", "MISSING_SECRET", key + " 설정 필요")
    if not os.path.exists(CORP_CODE_FILE):
        update_corp_code_file()
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise MonitorError("상태 파일", "INVALID_STATE", "JSON 객체 필요")
    else:
        state = {}
    with open(COMPANIES_FILE, encoding="utf-8") as f:
        companies = list(dict.fromkeys(line.strip() for line in f if line.strip()))
    if not companies:
        raise MonitorError("관심 기업", "EMPTY_COMPANIES", "기업 목록이 비어 있음")
    excluded_patterns = load_excluded_report_patterns(EXCLUDED_REPORT_PATTERNS_FILE)
    errors, checked, consecutive_list_failures = [], 0, 0
    # One cooldown/recovery probe per run, before the circuit breaker can skip companies.
    # The cursor is untouched until the company list has actually been fetched.
    recovery_used = False
    try:
        for corp_name in companies:
            print(f"[{corp_name}] 검색 시작...", flush=True)
            try:
                code = get_corp_code_from_file(corp_name)
                if not code:
                    raise MonitorError("DART 고유번호 조회", "CORP_CODE_NOT_FOUND", "회사명/상장 코드 확인 필요")
                try:
                    df = get_recent_filings(code)
                except MonitorError as exc:
                    if recovery_used or exc.code not in DART_RECOVERY_CODES:
                        raise
                    recovery_used = True
                    print(f"DART 일시 장애 복구 대기: {corp_name} | {exc}; {DART_RECOVERY_DELAY}초 후 재조회", flush=True)
                    time.sleep(DART_RECOVERY_DELAY)
                    df = get_recent_filings(code)
                    print(f"DART 조회 복구 완료: {corp_name}", flush=True)
                consecutive_list_failures = 0
            except Exception as exc:
                report_error(errors, corp_name, exc)
                if isinstance(exc, MonitorError) and exc.code == "CORP_CODE_NOT_FOUND":
                    continue
                consecutive_list_failures += 1
                if (isinstance(exc, MonitorError) and exc.global_failure) or consecutive_list_failures >= 3:
                    report_error(errors, "전체", MonitorError("DART 공시 목록", "CIRCUIT_BREAKER",
                                 "연속 조회 실패 또는 전역 오류; 나머지 기업은 다음 실행에서 확인"))
                    break
                continue
            if df.empty:
                checked += 1
                continue
            last_receipt = state.get(corp_name, "00000000000000")
            if not isinstance(last_receipt, str) or not re.fullmatch(r"\d{14}", last_receipt):
                report_error(errors, corp_name, MonitorError("상태 파일", "INVALID_CURSOR", "저장 접수번호 형식 오류"))
                continue
            complete = True
            for _, row in df[df["rcept_no"] > last_receipt].iterrows():
                receipt = row["rcept_no"]
                if is_excluded_report(row["report_nm"], excluded_patterns):
                    state[corp_name] = receipt
                    continue
                link = f"https://dart.fss.or.kr/dsaf001/main.do?rcpNo={receipt}"
                try:
                    result = analyze_content(row)
                    send_telegram(f"🚨 *DART 알림: {row['corp_name']}*\n📄 {row['report_nm']}\n"
                                  f"🔗 [링크 보기]({link})\n\n📝 *AI 분석 보고서:*\n{result}")
                except Exception as exc:
                    report_error(errors, corp_name, exc, receipt)
                    if isinstance(exc, MonitorError) and exc.stage == "Telegram 전송":
                        # 전송 실패 시 해당 공시 이후 커서를 이동시키지 않는다.
                        complete = False
                        break
                    # 분석/원문 오류도 공시 제목과 링크는 전달하여 정보 누락 방지.
                    try:
                        send_telegram(f"⚠️ DART 공시 (AI 분석 미완료): {corp_name}\n{row['report_nm']}\n"
                                      f"접수번호: {receipt}\n{link}\n오류: {safe(exc)}", markdown=False)
                    except Exception as delivery_error:
                        report_error(errors, corp_name, delivery_error, receipt)
                        complete = False
                        break
                state[corp_name] = receipt
                print(f"공시 전달 완료: {receipt}", flush=True)
            if complete:
                checked += 1
    finally:
        # 성공적으로 전송/제외한 공시의 상태를 부분 실패 시에도 보존한다.
        atomic_write(STATE_FILE, json.dumps(state, ensure_ascii=False, indent=4).encode("utf-8"))
        write_summary(errors, checked, len(companies))
    return 1 if errors else 0


if __name__ == "__main__":
    try:
        if len(sys.argv) > 1 and sys.argv[1] == "refresh":
            if not DART_API_KEY:
                raise MonitorError("설정 확인", "MISSING_SECRET", "DART_API_KEY 설정 필요")
            update_corp_code_file()
            sys.exit(0)
        sys.exit(main())
    except Exception as exc:
        errors = []
        report_error(errors, "전체", exc)
        write_summary(errors, 0, 0)
        sys.exit(1)
