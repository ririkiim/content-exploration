# Register the OAuth (gpt-6-sol) pipeline_config used by the extraction worker.

import argparse
import os
from enrichment.extraction.oauth_runner import build_config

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
                (config["config_hash"],)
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


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--run", action="store_true")
    args = parser.parse_args()
    config = build_config()
    print("config_hash:", config["config_hash"])
    print("model:", config["model"])
    import psycopg
    from psycopg.rows import dict_row
    dsn = os.environ["ENRICHMENT_DB_DSN"]
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        row = conn.execute("SELECT parameters FROM enrichment.pipeline_config WHERE config_id=5 AND config_hash=%s", ("bd670a2906909174d19273c9cad575108a6e40e22787f5b05dec576bc27f2edc",)).fetchone()
        if not row:
            raise RuntimeError("Reference config 5 missing")
        old = row["parameters"]["original_config"]
        ignored = {"config_hash", "transport_code_hashes"}
        if {k:v for k,v in old.items() if k not in ignored} != {k:v for k,v in config.items() if k not in ignored}:
            raise RuntimeError("Core config differs from config 5; registration blocked")
        print("Core config comparison: PASS")
        existing = conn.execute("SELECT config_id FROM enrichment.pipeline_config WHERE config_hash=%s", (config["config_hash"],)).fetchone()
        print("Existing config:", existing)
    if args.run:
        register_config(config, dsn, "chatgpt_oauth")
    else:
        print("DRY RUN: no writes, no inference")

if __name__ == "__main__":
    main()
