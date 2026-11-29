본 프로젝트는 시스템 통합 및 검증을 관리합니다.

`no_shot` 브랜치에서는 현재 PC 제어 프로그램의 자동·수동 보조 출력 요청과 펌웨어 출력 경로를 제거했습니다. SPACE·컨트롤러 버튼의 해당 동작, 정렬 유지 트리거와 `--disable_shot` 옵션은 더 이상 존재하지 않습니다.

루트 `.venv`를 공유합니다. 저장소 루트 기준 설치 예시는 `python -m pip install -r software/requirements.txt`, 실행 예시는 `python -m software.test.program_entry.<모듈명>`입니다. 이 모듈 실행 예시는 저장소 루트가 Python 검색 경로에 있어야 합니다.

로그는 `logger/_logs/`에 저장합니다. 단일 파일은 `YYYYMMDD_HHMMSS.csv`, 복수 파일은 `YYYYMMDD_HHMMSS/`, 분석 결과는 `logger/_logs/analysis/YYYYMMDD_HHMMSS/`에 둡니다.

담당자 : 고규범
