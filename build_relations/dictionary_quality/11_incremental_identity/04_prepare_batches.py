import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent

def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()

def dump(obj):
    return json.dumps(
        obj, ensure_ascii=False, sort_keys=True
    )

def main():
    p = argparse.ArgumentParser()
    p.add_argument("--prepared", required=True, type=Path)
    p.add_argument("--max-jobs", type=int, default=20)
    p.add_argument("--max-chars", type=int, default=40000)
    args = p.parse_args()

    prompt = (HERE / "review_prompt.txt").read_text()
    policy = json.loads((HERE / "policy.json").read_text())

    source = (
        args.prepared / "review_jobs" / "jobs.jsonl"
    )

    jobs = [
        json.loads(line)
        for line in source.read_text().splitlines()
        if line.strip()
    ]

    assert len({j["job_id"] for j in jobs}) == len(jobs)

    held = {"HOLD_CONTEXT", "GROUP_CONFLICT"}

    selected = [
        j for j in jobs if j["kind"] not in held
    ]

    selected.sort(
        key=lambda j: (j["kind"], j["job_id"])
    )

    batches = []
    current = []

    def size(items):
        return len(prompt) + len(dump({"jobs": items}))

    for job in selected:
        if size([job]) > args.max_chars:
            raise ValueError(
                f"Oversized job: {job['job_id']}"
            )

        if current and (
            len(current) >= args.max_jobs
            or size(current + [job]) > args.max_chars
        ):
            batches.append(current)
            current = []

        current.append(job)

    if current:
        batches.append(current)

    out = args.prepared / "llm_batches"
    out.mkdir(exist_ok=True)

    manifest = []

    def save(path, text):
        if path.exists():
            if path.read_text() != text:
                raise ValueError(
                    f"Existing output differs: {path}"
                )
        else:
            path.write_text(text)

    def save_batch(name, items):
        request = {
            "prompt_hash": digest(prompt),
            "policy_version": policy["policy_version"],
            "policy_hash": digest(dump(policy)),
            "jobs": items
        }

        request["batch_id"] = digest(
            dump(request)
        )[:24]

        save(
            out / f"{name}.json",
            json.dumps(
                request, ensure_ascii=False, indent=2
            )
        )

        return {
            "file": f"{name}.json",
            "batch_id": request["batch_id"],
            "jobs": len(items),
            "input_chars": size(items)
        }

    for i, batch in enumerate(batches, 1):
        manifest.append(
            save_batch(f"batch_{i:03d}", batch)
        )

    pilot = []

    for kind, n in [
        ("PAIR", 4),
        ("GROUP", 4),
        ("CONTEXT_LABEL", 2),
        ("CONTEXT_PAIR", 2)
    ]:
        pilot.extend([
            j for j in selected if j["kind"] == kind
        ][:n])

    assert len(pilot) == 12
    assert size(pilot) <= args.max_chars

    pilot_info = save_batch("pilot", pilot)

    summary = {
        "total_jobs": len(jobs),
        "selected": len(selected),
        "held": len(jobs) - len(selected),
        "batch_count": len(batches),
        "pilot": pilot_info,
        "batches": manifest
    }

    save(
        out / "manifest.json",
        json.dumps(summary, ensure_ascii=False, indent=2)
    )

    print("=== LLM 배치 생성 ===")
    print("전체 작업:", len(jobs))
    print("검증 대상:", len(selected))
    print("보류:", len(jobs) - len(selected))

    for k, v in sorted(Counter(
        j["kind"] for j in selected
    ).items()):
        print(k, v)

    print("전체 배치:", len(batches))
    print("최대 배치 문자:", max(
        (x["input_chars"] for x in manifest),
        default=0
    ))
    print("파일럿:", len(pilot))
    print("파일럿 문자:", pilot_info["input_chars"])
    print("저장:", out)
    print("LLM 호출: 0 / DB 변경: 없음")

if __name__ == "__main__":
    main()
