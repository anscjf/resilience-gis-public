"""County observations and official apartment CSV import boundaries."""
import csv
import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "national_stats"
sys.path.insert(0, str(ROOT))
from housing_prices import aggregate_molit_csv
from national_stats import NationalStatsStore


class CountyPriceTests(unittest.TestCase):
    def test_default_import_preserves_seed_and_merges_newest_county_observations(self):
        with TemporaryDirectory(dir=ROOT) as temporary:
            stage = Path(temporary)
            data = stage / "data" / "national_stats"
            scripts = stage / "scripts"
            data.mkdir(parents=True)
            scripts.mkdir()
            shutil.copy2(ROOT / "housing_prices.py", stage)
            script = scripts / "import_housing_prices.py"
            shutil.copy2(ROOT / "scripts" / script.name, script)
            seed_names = ("kosis_county_2025.json", "apartment_prices_seoul_2025.json", "apartment_prices_molit_2025.json")
            seed_bytes = {name: (DATA / name).read_bytes() for name in seed_names}
            for name, contents in seed_bytes.items():
                (data / name).write_bytes(contents)

            def export(name, year, amount):
                path = stage / name
                with path.open("w", encoding="utf-8", newline="") as file:
                    csv.writer(file).writerows([
                        ["시군구", "전용면적(㎡)", "계약년월", "계약일", "거래금액(만원)", "해제사유발생일"],
                        ["강원특별자치도 춘천시 효자동", 100, f"{year}01", 3, amount, "-"],
                    ])
                return path

            def import_csv(path, year=2025):
                result = subprocess.run([sys.executable, "-X", "utf8", str(script), "--year", str(year), str(path)],
                                        check=True, capture_output=True, encoding="utf-8")
                return Path(json.loads(result.stdout)["output"])

            first_csv = export("first.csv", 2025, 40000)
            first = import_csv(first_csv)
            second = import_csv(export("second.csv", 2025, 50000))
            other_year = import_csv(export("other_year.csv", 2024, 99000), 2024)
            first_bytes = first.read_bytes()
            self.assertEqual(import_csv(first_csv), first)
            self.assertEqual(first.read_bytes(), first_bytes)
            self.assertNotEqual(first, second)
            self.assertRegex(first.name, r"^apartment_prices_molit_2025_[a-f0-9]{16}\.json$")
            self.assertRegex(other_year.name, r"^apartment_prices_molit_2024_")
            for name, contents in seed_bytes.items():
                self.assertEqual((data / name).read_bytes(), contents)

            store = NationalStatsStore(data)
            self.assertEqual(len(store.county_prices), 47)
            for name, value, count in [("서울특별시 종로구", 1413.89, 584), ("부산광역시 영도구", 341.297, 733),
                                       ("대전광역시 서구", 456.123, 5283)]:
                price = store.lookup(name)["indicators"]["price_per_m2_manwon"]
                self.assertEqual((price["value"], price["n_transactions"]), (value, count))
            latest = store.lookup("강원특별자치도 춘천시")["indicators"]["price_per_m2_manwon"]
            self.assertEqual(latest["value"], 500)
            self.assertEqual(latest["snapshot"]["file"], second.name)
            self.assertEqual(latest["source"]["id"], "molit_apartment_trade_csv")

    def test_seoul_observation_exposes_source_and_transaction_count(self):
        with TemporaryDirectory(dir=ROOT) as temporary:
            for name in ("kosis_county_2025.json", "apartment_prices_seoul_2025.json"):
                (Path(temporary) / name).write_bytes((DATA / name).read_bytes())
            store = NationalStatsStore(temporary)
        self.assertEqual(len(store.county_prices), 25)
        self.assertEqual(sum(row["price_n_transactions"] for row in store.county_prices.values()), 75129)
        jongno = store.lookup("서울특별시 종로구")
        price = jongno["indicators"]["price_per_m2_manwon"]
        self.assertEqual(price["value"], 1413.89)
        self.assertEqual(price["n_transactions"], 584)
        self.assertEqual(price["unit"], "만원/㎡")
        self.assertEqual(price["reference_period"], {"start": "2025-01-01", "end": "2025-12-31"})
        self.assertEqual(price["granularity"], "시군구")
        self.assertEqual(price["source"]["id"], "seoul_apartment_trade_2025")
        self.assertIsNone(store.lookup("부산광역시 영도구")["metrics"]["price_n_transactions"])

    def test_cli_handles_official_header_preamble_encodings_and_filters(self):
        header = ["NO", "시군구", "전용면적(㎡)", "계약년월", "계약일", "거래금액(만원)",
                  "해제사유발생일", "분양권여부", "입주권여부", "법정동코드"]
        # Synthetic rows exercise parsing only. The temporary cache is never shipped.
        seoul = [
            [1, "서울특별시 종로구 내수동", 100, 202501, 1, "60,000", "-", "N", "N", "1111011800"],
            [2, "서울특별시 종로구 내수동", 50, 202512, 31, "50,000", "", "N", "N", "11110"],
            [3, "서울특별시 종로구 내수동", 50, 202502, 1, 100000, "20250215", "N", "N", "11110"],
            [4, "서울특별시 종로구 내수동", 50, 202501, 1, 100000, "", "N", "Y", "11110"],
            [5, "서울특별시 종로구 내수동", 50, 202501, 1, 100000, "", "Y", "N", "11110"],
            [6, "서울특별시 종로구 내수동", 50, 202412, 31, 100000, "", "N", "N", "11110"],
            [7, "서울특별시 종로구 내수동", 0, 202501, 1, 100000, "", "N", "N", "11110"],
            [8, "서울특별시 종로구 내수동", 50, 202502, 30, 100000, "", "N", "N", "11110"],
            [9, "서울특별시 종로구 내수동", 50, 202501, 1, 100000, "", "N", "N", "11140"],
            [10, "중구 남대문로1가", 50, 202501, 1, 100000, "", "N", "N", ""],
        ]
        busan = [[1, "부산 영도구 동삼동", 80, 202506, 7, "32,000", "", "N", "N", "26200"]]
        with TemporaryDirectory(dir=ROOT) as temporary:
            tmp = Path(temporary)
            paths = []
            for name, encoding, rows in [("서울.csv", "cp949", seoul), ("부산.csv", "utf-8-sig", busan)]:
                path = tmp / name
                paths.append(path)
                with path.open("w", encoding=encoding, newline="") as file:
                    writer = csv.writer(file)
                    writer.writerows([['자료 제공 : 국토교통부'], [], header, *rows])
            catalog = tmp / "kosis_county_2025.json"
            catalog.write_bytes((DATA / catalog.name).read_bytes())
            output = tmp / "apartment_prices_molit_2025.json"
            result = subprocess.run(
                [sys.executable, "-X", "utf8", str(ROOT / "scripts" / "import_housing_prices.py"),
                 "--output", str(output), *map(str, paths)], check=True, capture_output=True, encoding="utf-8",
            )
            self.assertEqual(json.loads(result.stdout)["valid_transactions"], 3)
            cache = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(cache["counts"], {
                "input_rows": 11, "valid_transactions": 3, "cancelled_or_unknown_status": 1,
                "rights_or_other_type": 2, "outside_period": 1, "invalid_price_or_area": 1,
                "invalid_contract_date": 1, "unmatched_region": 2,
            })
            self.assertEqual([row["encoding"] for row in cache["input_files"]], ["CP949", "UTF-8"])
            store = NationalStatsStore(tmp)
            jongno = store.lookup("서울특별시 종로구")
            self.assertEqual(jongno["metrics"]["price_per_m2_manwon"], 800)
            self.assertEqual(jongno["metrics"]["price_n_transactions"], 2)
            self.assertEqual(store.lookup("부산광역시 영도구")["metrics"]["price_per_m2_manwon"], 400)
            self.assertIsNone(store.lookup("서울특별시 중구")["metrics"]["price_per_m2_manwon"])
            self.assertEqual(jongno["indicators"]["price_per_m2_manwon"]["source"]["floor_area_definition"], "전용면적")

            duplicated = tmp / "overlap.csv"
            with duplicated.open("w", encoding="utf-8", newline="") as file:
                csv.writer(file).writerows([header, *seoul[:1]])
            with self.assertRaisesRegex(ValueError, "동일 시군구"):
                aggregate_molit_csv([paths[0], duplicated], store.records, 2025)


if __name__ == "__main__":
    unittest.main()
