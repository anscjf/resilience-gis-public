"""Import official MOLIT apartment-sale CSVs into the local county price cache."""
import argparse
import csv
import hashlib
import json
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from housing_prices import aggregate_molit_csv


def main() -> None:
    data_dir = ROOT / "data" / "national_stats"
    parser = argparse.ArgumentParser(
        description="국토교통부 실거래가 공개시스템의 아파트·매매 CSV를 시군구별로 집계합니다.",
        epilog="시도별로 같은 계약연도 전체를 내려받고, 시군구가 겹치지 않는 파일을 입력하세요.",
    )
    parser.add_argument("csv_files", type=Path, nargs="+", metavar="CSV")
    parser.add_argument("--year", type=int, default=2025, help="계약연도 (기본 2025)")
    parser.add_argument("--regions", type=Path, default=data_dir / "kosis_county_2025.json",
                        help="시군구 코드와 전체 지역명이 담긴 공식 관측 캐시")
    parser.add_argument("--output", type=Path, help="출력 JSON 경로 (기본 연도·입력 해시로 구분된 스냅샷)")
    args = parser.parse_args()
    output = args.output
    temporary = None
    try:
        regions = json.loads(args.regions.read_text(encoding="utf-8"))["records"]
        cache = aggregate_molit_csv(args.csv_files, regions, args.year)
        if output is None:
            inputs = sorted(item["sha256"] for item in cache["input_files"])
            digest = hashlib.sha256("\n".join(inputs).encode("ascii")).hexdigest()[:16]
            output = data_dir / f"apartment_prices_molit_{args.year}_{digest}.json"
            if output.is_file():
                existing = json.loads(output.read_text(encoding="utf-8"))
                if sorted(item["sha256"] for item in existing["input_files"]) != inputs:
                    raise ValueError("입력 해시가 기존 스냅샷과 충돌합니다. --output으로 별도 경로를 지정하세요.")
                print(json.dumps({"output": str(output), "counties": len(existing["records"]),
                                  **existing["counts"]}, ensure_ascii=False))
                return
        if output.suffix.lower() != ".json":
            raise ValueError("출력 경로 확장자는 .json이어야 합니다.")
        if output.resolve() in {path.resolve() for path in [args.regions, *args.csv_files]}:
            raise ValueError("출력 경로는 원본 CSV 또는 지역 코드 파일과 달라야 합니다.")
        output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=output.parent, delete=False) as file:
            temporary = Path(file.name)
            json.dump(cache, file, ensure_ascii=False, separators=(",", ":"))
            file.write("\n")
        temporary.replace(output)
    except (OSError, ValueError, csv.Error, KeyError) as error:
        parser.error(str(error))
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()
    print(json.dumps({"output": str(output), "counties": len(cache["records"]), **cache["counts"]}, ensure_ascii=False))


if __name__ == "__main__":
    main()
