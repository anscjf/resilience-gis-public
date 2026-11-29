# 기후길 · 생활인프라 접근성 분석

폭염이나 결빙이 발생할 때 경사지 주거지에서 병원·복지시설에 도달하기 쉬운지, 어디에 회복 거점(Resilience Hub)을 두면 접근성이 개선되는지 지도에서 비교하는 GIS 웹앱입니다.

[서비스 열기](https://resilience-gis-free.onrender.com/) · [분석 방법](docs/ANALYSIS.md) · [배포 안내](README_DEPLOY.md)

## 주요 기능

| 기능 | 분석 내용 |
| --- | --- |
| 기후별 보행 접근성 | 보행망과 방향별 경사를 반영해 평상시·폭염·결빙 조건의 이동시간과 도달 표본 비교 |
| 회복 거점 후보 선정 | 고령·장애·수급자 지표, 교통 공백, 경사, 지역 주택가격, 차량 접근성을 이용한 후보 평가 |
| 연중 거점 조합 | 세 기후 조건 중 가장 낮은 도달률을 높이는 고정 조합 선정, 거점 운영 중단·한 곳 추가 비교 |
| 생활시설 여정 비교 | 버스·지하철, 수요응답형 교통(DRT), 거점과 DRT를 잇는 방식의 전체 이동·실외 대기 시간 비교 |
| 결과 내보내기 | 지도와 분석 근거를 인쇄용 PDF로 저장하고, GeoJSON·JSON으로 결과를 보관하거나 재현 |

기본 예시는 서울 동작구의 후보 28곳과 출발 표본 24곳입니다. 저장된 영역은 전국 지역 검색 화면에서 불러올 수 있습니다. 거점 후보는 현장 조사 시작점이며, 도달률은 분석에 사용한 출발 표본을 기준으로 계산합니다.

## 실행

Docker를 실행할 수 있는 환경에서 아래 명령을 사용합니다. 이미지에는 Python 3.12와 기본 분석 자료가 들어 있습니다.

```bash
git clone https://github.com/anscjf/resilience-gis-public.git
cd resilience-gis-public
docker build -t resilience-gis:local .
docker run --rm -p 127.0.0.1:7860:7860 resilience-gis:local
```

브라우저에서 `http://127.0.0.1:7860`을 엽니다. 초기화 결과는 `/api/health`에서 확인할 수 있습니다. 포함된 기본 영역 분석은 별도 API 키 없이 실행됩니다. 새 영역 수집과 지도 바탕은 외부 자료 서비스에 연결합니다.

## 프로젝트 구조

| 경로 | 역할 |
| --- | --- |
| `app.py`, `deploy_server.py` | FastAPI, 서비스 초기화와 준비 상태 확인 |
| `gis_engine.py`, `climate_accessibility.py`, `planning_service.py` | 도로망 분석, 기후별 접근성 계산과 후보 조합 비교 |
| `area_service.py`, `national_gis.py`, `national_stats.py` | 지역 검색과 분석 공간자료 로딩·수집 |
| `journey_service.py`, `journey_transit.py` | 대중교통·DRT 경로와 시간 비교 |
| `analysis_snapshot.py`, `static/analysis-report.js` | 분석 기록 재현과 인쇄 보고서 |
| `static/`, `data/` | 지도 화면과 분석용 저장 자료 |
| `tests/`, `.github/workflows/` | Python 단위·API 테스트와 컨테이너 검증 |
| `Dockerfile`, `render.yaml` | 실행 이미지와 Render 배포 설정 |

## 자료와 출처

보행·차량망과 일부 버스 노선은 OpenStreetMap 기여자의 데이터를 가공했으며 원자료와 해당 파생 데이터는 ODbL을 따릅니다. 지형은 Mapzen Terrain Tiles의 고도 자료에서 약 30m DEM과 경사를 계산해 사용합니다. [OpenStreetMap 출처](https://www.openstreetmap.org/copyright) · [ODbL](https://opendatacommons.org/licenses/odbl/1-0/) · [Terrain Tiles 출처](https://registry.opendata.aws/terrain-tiles/) · [지형 자료 표기 안내](https://github.com/tilezen/joerd/blob/master/docs/attribution.md)

행정동 경계는 통계청 통계지리정보서비스(SGIS)의 공공누리 제1유형 자료를 `vuski/admdongkor`에서 가공한 데이터로, 가공물은 CC BY 4.0으로 배포됩니다. 이 프로젝트는 경계를 지역별 분석 범위에 맞춰 단순화합니다. 법정동 경계는 국토교통부 V-World 자료를 `KnellBalm/kr-admin-geojson`에서 가공한 데이터를 사용합니다. [SGIS](https://sgis.mods.go.kr/) · [행정동 가공물 조건](https://github.com/vuski/admdongkor/blob/master/LICENSE-DATA) · [법정동 가공 경계](https://github.com/KnellBalm/kr-admin-geojson) · [국토교통부 법정구역정보](https://www.data.go.kr/data/15123903/openapi.do)

KOSIS와 서울시 인구·복지 통계, 국토교통부 아파트 실거래, 지역 교통 운영기관 자료를 사용합니다. 화면의 자료 탭과 저장 자료의 메타데이터에 출처와 기준일을 보존합니다. 자료별 가공 방식과 적용 지역은 [분석 방법](docs/ANALYSIS.md)에 정리했습니다.

## 검증

로컬 Python 3.12 환경에서 아래 명령으로 단위·API 테스트를 실행합니다.

```bash
python -m pip install -r requirements.txt httpx2
python -m unittest discover -s tests -v
```

GitHub Actions는 Docker 이미지를 빌드한 뒤 제한된 메모리와 CPU에서 서버 초기화, 저장 영역 로딩, 기후·거점 분석 API를 확인합니다. [컨테이너 검증](https://github.com/anscjf/resilience-gis-public/actions/workflows/verify-container.yml)
