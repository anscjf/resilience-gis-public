# GIS 서비스 배포 묶음

이 폴더는 Python 서버·지도 화면·검증된 공개 GIS 자료를 함께 실행하는 Docker 배포용 묶음입니다. 원본 `resilience-gis-studio`와 별도로 관리합니다. 컨테이너 이미지는 런타임 파일만 복사하며 보고서·실행 로그·개인 설정·인증 파일을 포함하지 않습니다.

## 실행 조건

- Python 3.12, Linux x86_64, Debian bookworm 기반입니다. 고정된 요구 버전에는 Python 3.12 이상이 필요합니다.
- `data/`에 기본 `bootstrap.json`, `candidate_context.json`, `graphs.pkl` 등이 포함되어야 합니다. 비어 있는 볼륨으로 이 폴더를 가리면 기본 엔진이 시작되지 않습니다.
- 프로세스는 UID/GID 1000으로 실행하며 `data/`에 쓸 수 있어야 합니다. 새 GIS·검색 캐시는 이 폴더 아래에 저장합니다.
- 작업 상태와 영역 엔진이 프로세스 메모리에 있으므로 기본 구성은 단일 replica·Uvicorn worker 1개입니다.
- 메모리는 1GiB 이상을 출발점으로 검토합니다. 지역을 추가로 불러오면 메모리와 디스크 사용량이 증가합니다.

`PORT` 환경변수의 기본값은 `7860`이며 서버는 `0.0.0.0`에 바인딩합니다. `OMP_NUM_THREADS`, `OPENBLAS_NUM_THREADS`, `MKL_NUM_THREADS`는 이미지에서 각각 `1`로 설정합니다. 실행기에는 외부 AI 키가 필요하지 않습니다.

## Docker로 확인하기

저장소 루트에서 다음 명령을 실행합니다.

```sh
docker build -t resilience-gis:local .
docker run --name resilience-gis-local --rm -p 127.0.0.1:7860:7860 resilience-gis:local
```

같은 컴퓨터의 브라우저에서 `http://127.0.0.1:7860`을 엽니다. 위 명령은 로컬 검증용입니다. 공개 서비스 주소·TLS·호스팅 설정은 선택한 배포 환경에서 별도로 구성합니다.

컨테이너 시작 시 `deploy_server.py`가 실제 `app.engines()` 초기화와 자료 폴더 쓰기 권한을 먼저 확인합니다. 실패하면 포트를 열지 않고 종료합니다. Docker 상태 확인도 `/api/health`의 HTTP 상태뿐 아니라 JSON의 `status=ok`, 앱 식별자, 엔진 오류 유무까지 검사합니다.

서버를 열지 않고 초기화만 확인할 수 있습니다.

```sh
docker run --rm resilience-gis:local --preflight-only
```

## CI 검증

`.github/workflows/verify-container.yml`은 Ubuntu에서 Docker 이미지를 빌드한 뒤 다음 항목을 검사합니다.

1. 루프백에만 노출한 시험 컨테이너의 JSON 준비 상태
2. UID 1000 실행 여부
3. 동작구·거점 1개·보행 반경 500m의 실제 `/api/optimize` 응답
4. 성공·실패 모두 시험 컨테이너 종료

CI는 공개 서버를 제공하거나 터널을 열지 않습니다. 이 환경에는 Docker가 설치되어 있지 않아 작성 시점의 Docker 빌드·컨테이너 실행·GitHub Actions 통과는 아직 검증되지 않았습니다. 실제 CI 결과를 확인한 뒤 배포 상태를 판단해야 합니다.

## 자료 저장과 외부 연결

이미지에 포함된 지역은 기본 자료로 다시 실행할 수 있습니다. 영속 디스크가 없는 환경에서 새로 수집한 지역과 검색 캐시는 컨테이너 교체·재시작 시 사라질 수 있습니다. 영속 디스크를 사용할 때는 기본 자료가 가려지지 않도록 초기 복사 절차 또는 저장 경로 구성이 필요합니다.

지역 검색은 Nominatim, 신규 도로·건물·시설 수집은 OSM Map API, 지형은 공개 Terrain Tiles에 연결합니다. 외부 서버 제한·네트워크 상태 때문에 새 영역 수집에는 시간이 걸리거나 실패할 수 있습니다. 현재 신규 GIS 작업은 실행 스레드 1개와 제한된 대기열을 사용합니다.

화면과 API는 같은 서버에서 제공하는 구조입니다. 별도 도메인의 프런트엔드가 API를 호출하는 CORS 연동과 다른 사이트의 임베드는 이 배포 묶음에서 검증하지 않았습니다.

후보는 실제 도로망의 조사 시작점이며 공실·소유권·임대 가능성을 확인한 건물이 아닙니다. 주택가격은 지역 아파트 거래의 참고값이고, 통계·기후·교통 시연 결과를 실제 서비스 수요나 운행 성과로 해석하지 않습니다. 원자료의 출처와 이용조건은 `data/`의 메타데이터 및 화면에 표시합니다.

구성 기준: [Dockerfile 공식 문서](https://docs.docker.com/reference/dockerfile/), [GitHub checkout 공식 저장소](https://github.com/actions/checkout).
