import argparse
import hashlib
import json
from pathlib import Path


# ============================================================
# 01. 설정
# ============================================================

EXPECTED_CONFIG_HASH = (
    "6f3807b156a7301af9c0e321d80a9a402"
    "1a3de7edd229f1ac50b0006258a38da"
)

REPORT_PATH = Path(
    "data/enrichment/pilot_v321_final/"
    "final_pilot_report.json"
)

MODULE_DIR = Path(__file__).resolve().parent.parent


# ============================================================
# 02. 설정 파일 로드 및 검증
# ============================================================

def read_json(path):
    return json.loads(
        path.read_text(encoding="utf-8")
    )


def sha256_json(value):

    serialized = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )

    return hashlib.sha256(
        serialized.encode("utf-8")
    ).hexdigest()


def load_config():

    report = read_json(REPORT_PATH)

    configs = []

    for content in report["contents"]:

        result_path = Path(
            content["result_path"]
        )

        config_path = (
            result_path.parent / "config.json"
        )

        config = read_json(config_path)

        if config["config_hash"] != EXPECTED_CONFIG_HASH:
            raise ValueError(
                f"설정 해시 불일치: {config_path}"
            )

        configs.append(config)

    if not configs:
        raise ValueError("등록할 설정 없음")

    first = configs[0]

    for config in configs[1:]:
        if config != first:
            raise ValueError(
                "파일럿 간 설정 내용 불일치"
            )

    print(
        "동일 설정 확인:",
        len(configs),
        "개 실행"
    )

    return first


def verify_config(config):

    payload = {
        key: value
        for key, value in config.items()
        if key != "config_hash"
    }

    computed_hash = sha256_json(payload)

    if computed_hash != EXPECTED_CONFIG_HASH:
        raise ValueError(
            "설정 내용 해시 검증 실패\n"
            f"expected: {EXPECTED_CONFIG_HASH}\n"
            f"actual:   {computed_hash}"
        )

    expected_fields = {
        "pipeline_version": "enrichment-v3.2",
        "prompt_version": "semantic-expansion-v3.2.1",
        "input_schema_version": "semantic-input-v3.2",
        "output_schema_version": "semantic-topic-v3.2",
        "validator_version": "semantic-validator-v3.2",
        "role_version": "v2",
        "model": "gpt-5.6",
    }

    for key, expected in expected_fields.items():

        if config.get(key) != expected:
            raise ValueError(
                f"설정값 불일치: {key}"
            )

    for filename, expected_hash in (
        config["code_hashes"].items()
    ):

        path = MODULE_DIR / filename

        if not path.is_file():
            raise FileNotFoundError(path)

        actual_hash = hashlib.sha256(
            path.read_bytes()
        ).hexdigest()

        if actual_hash != expected_hash:
            raise ValueError(
                f"기존 코드 변경 감지: {filename}"
            )

        print(f"[PASS] {filename}")

    print("\nConfig hash 검증 완료")


# ============================================================
# 03. DB 등록
# ============================================================

def register_config(config, dsn, provider):

    import psycopg
    from psycopg.rows import dict_row
    from psycopg.types.json import Jsonb

    parameters = {
        "request_parameters": config["parameters"],
        "input_schema_version": (
            config["input_schema_version"]
        ),
        "validator_version": (
            config["validator_version"]
        ),
        "role_version": config["role_version"],
        "code_hashes": config["code_hashes"],
        "original_config": config,
    }

    values = {
        "pipeline_version": config["pipeline_version"],
        "prompt_version": config["prompt_version"],
        "output_schema_version": (
            config["output_schema_version"]
        ),
        "provider": provider,
        "model_name": config["model"],
        "system_prompt": config["system_prompt"],
        "user_prompt_template": (
            config["user_prompt_template"]
        ),
        "parameters": parameters,
        "config_hash": config["config_hash"],
    }

    sql = """
        INSERT INTO enrichment.pipeline_config (
            pipeline_version,
            prompt_version,
            output_schema_version,
            provider,
            model_name,
            system_prompt,
            user_prompt_template,
            parameters,
            config_hash
        )
        VALUES (
            %(pipeline_version)s,
            %(prompt_version)s,
            %(output_schema_version)s,
            %(provider)s,
            %(model_name)s,
            %(system_prompt)s,
            %(user_prompt_template)s,
            %(parameters)s,
            %(config_hash)s
        )
        ON CONFLICT (config_hash)
        DO NOTHING
        RETURNING config_id
    """

    with psycopg.connect(
        dsn,
        row_factory=dict_row,
    ) as conn:

        with conn.cursor() as cur:

            db_values = {
                **values,
                "parameters": Jsonb(parameters),
            }

            cur.execute(sql, db_values)

            inserted = cur.fetchone()

            cur.execute(
                """
                SELECT *
                FROM enrichment.pipeline_config
                WHERE config_hash = %s
                """,
                (EXPECTED_CONFIG_HASH,),
            )

            row = cur.fetchone()

            if row is None:
                raise RuntimeError(
                    "등록 결과 조회 실패"
                )

            for key, expected in values.items():

                if row[key] != expected:
                    raise ValueError(
                        f"DB 설정 내용 불일치: {key}"
                    )

            config_id = row["config_id"]

    print(
        "등록 상태:",
        "INSERTED" if inserted else "EXISTING",
    )

    print("config_id:", config_id)

    return config_id


# ============================================================
# 04. 실행
# ============================================================

def main():

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--run",
        action="store_true",
    )

    parser.add_argument(
        "--provider",
        default="department_llm",
    )

    args = parser.parse_args()

    config = load_config()

    verify_config(config)

    print("\n=== PIPELINE CONFIG ===")

    for key in [
        "pipeline_version",
        "prompt_version",
        "input_schema_version",
        "output_schema_version",
        "validator_version",
        "role_version",
        "model",
        "config_hash",
    ]:
        print(f"{key}: {config[key]}")

    if not args.run:

        print("\n[DRY RUN]")
        print("DB 변경 없음")
        print("LLM 호출 없음")

        return

    import os

    dsn = os.environ.get(
        "ENRICHMENT_DB_DSN"
    )

    if not dsn:
        raise RuntimeError(
            "ENRICHMENT_DB_DSN 환경변수 필요"
        )

    register_config(
        config,
        dsn,
        args.provider,
    )

    print("\n설정 등록 및 검증 완료")
    print("LLM 호출 없음")


if __name__ == "__main__":
    main()