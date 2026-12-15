# Call GPT through the local ChatGPT OAuth bridge (Electron devkit, Mac or Windows; OAUTH_DEVKIT_DIR overrides).

import json
import os
import subprocess
import time

from pathlib import Path


DEVKIT = Path(os.environ.get("OAUTH_DEVKIT_DIR") or (
    Path(os.environ["LOCALAPPDATA"]) / "ce/sign-in-with-chatgpt-devkit"
    if os.name == "nt" else Path.home() / "Desktop/workspace/sign-in-with-chatgpt-devkit"
)).resolve()

# Launch the actual executable, not a Windows batch wrapper.
ELECTRON = (DEVKIT / "node_modules/electron/dist/electron.exe"
            if os.name == "nt" else DEVKIT / "node_modules/.bin/electron")
if os.name == "nt" and not ELECTRON.is_file():
    # Electron's package entry point resolves its installed binary path.
    ELECTRON = DEVKIT / "node_modules/electron/cli.js"

BRIDGE = DEVKIT / "content-exploration-book.cjs"


class OAuthExecutionError(RuntimeError):
    pass


def check_environment():
    if not ELECTRON.is_file():
        raise FileNotFoundError(ELECTRON)

    if not BRIDGE.is_file():
        raise FileNotFoundError(BRIDGE)


def call_oauth(request_path, output_dir, timeout=300):

    check_environment()

    request_path = Path(request_path).resolve()
    output_dir = Path(output_dir).resolve()

    request = json.loads(
        request_path.read_text(encoding="utf-8")
    )

    if set(request) != {"model", "messages"}:
        raise ValueError("OAuth 요청 구조 불일치")

    if request["model"] != "gpt-6-sol":
        raise ValueError("OAuth 모델 불일치")

    if output_dir.exists():
        raise FileExistsError(output_dir)

    env = os.environ.copy()

    # 기존 API 인증 환경과 분리
    for key in (
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_MODEL",
    ):
        env.pop(key, None)

    env["OAUTH_REQUEST_PATH"] = str(request_path)
    env["OAUTH_OUTPUT_DIR"] = str(output_dir)

    started = time.perf_counter()

    try:
        process = subprocess.run(
            (["node", str(ELECTRON), str(BRIDGE)] if ELECTRON.suffix == ".js"
             else [str(ELECTRON), str(BRIDGE)]),
            cwd=DEVKIT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )

    except subprocess.TimeoutExpired as error:
        raise OAuthExecutionError(
            "OAuth 실행 시간 초과: 재호출 전 확인 필요"
        ) from error

    if process.returncode != 0:
        raise OAuthExecutionError(
            f"OAuth 실행 실패: exit={process.returncode}"
        )

    raw = (output_dir / "response_raw.txt").read_text(
        encoding="utf-8"
    )

    parsed = json.loads(raw)

    saved = json.loads(
        (output_dir / "response.json").read_text(
            encoding="utf-8"
        )
    )

    if parsed != saved:
        raise OAuthExecutionError("응답 파일 불일치")

    return {
        "raw_text": raw,
        "requested_model": request["model"],
        "response_model": None,
        "provider": "chatgpt_oauth",
        "provider_request_id": None,
        "token_usage": None,
        "elapsed_seconds": time.perf_counter() - started,
    }
