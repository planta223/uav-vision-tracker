# Quadcopter PR curve logger 구현 프롬프트

이 저장소에 비전 검출 성능을 평가하고 PR(Precision–Recall) curve의 원시 수치를 CSV로 추출하는 Python 프로그램을 구현하라. 아래 요구사항과 기존 프로젝트 개발 정책을 따른다. 이 문서는 구현 요청이며, PR curve logger가 이미 구현되어 있다는 의미가 아니다.

## 1. 확정된 요구사항과 현재 상태

- 기존에 사용하는 `software/vision/models/best.pt`를 그대로 평가한다.
- 모델 정보는 `software/vision/models/README.md`를 확인한다. 현재 모델은 `TomSmail/drone-yolo-v1`, YOLOv8n이며 `0=quadcopter`, `1=fixed-wing`이다.
- 평가 클래스는 **quadcopter(class 0)**로 실행 전체에서 고정한다. 첫 검출 이후에도 다른 클래스로 전환하지 않는다.
- 기존 latency logger v2는 첫 quadcopter 검출 시 기록을 시작하고, 검출이 끊겨도 명령으로 지정한 시간까지 기록을 유지한다. 이 동작은 유지한다.
- PR curve logger는 **라벨이 있는 이미지 데이터셋을 사용하는 별도 오프라인 프로그램**으로 만든다. latency 측정과 동시에 실행하거나 기존 제어 루프에 추론·평가 부하를 추가하지 않는다.
- 콘솔에는 진행 상태·요약·오류만 표시한다. 프리뷰, 실시간 그래프, 원본 영상 녹화, 검출 이미지 복사·저장은 하지 않는다. 그래프 생성은 기본적으로 끄고, 필요하면 별도 명시적 옵션으로만 제공한다.
- 시리얼 포트, 모터 제어, 펌웨어 변경, 발사 기능을 포함하지 않는다.
- 현재까지 확인된 저장소에는 PR 전용 logger와 라벨이 있는 검증 데이터셋이 없다. 구현 시 다시 확인하되, 데이터가 없으면 평가 성공이나 실측 결과를 만들어내지 않는다.
- 제작자가 공개한 Precision·Recall·mAP 요약 수치는 자체 평가 결과로 대체 사용하지 않는다. 요약 수치만으로 PR curve를 복원하지 않는다.

## 2. 먼저 확인할 파일과 개발 기준

- `AGENTS.md`가 있으면 적용 범위에 맞게 읽는다.
- `develop_guide.md`
- `software/requirements.txt`
- `software/vision/models/README.md`
- `software/vision/uav_tracker/detector.py`
- `software/test/logger/record_latency_v2.py`
- `software/test/logger/latency_logger_v2.py`
- `software/test/logger/README_v2.md`
- `software/test/logger/_logs/README.md`
- `software/test/mock_verify/`의 기존 테스트 관례

Python 3.12와 프로젝트 루트의 `.venv`를 사용한다. 의존성은 `software/requirements.txt`에서 관리하고, 설치된 Ultralytics 버전과 API를 확인한다. API가 불확실하면 공식 문서·공식 소스에서 검증한다. 추측한 API나 임의의 신규 패키지에 의존하지 않는다. 기존 작업 내용을 덮어쓰거나 되돌리지 않는다.

## 3. 평가 입력과 CLI

진입점은 `software/test/logger/evaluate_pr_curve.py`로 만든다. 아래는 **구현 후 지원해야 할 실행 예시**이며, 데이터셋 경로는 사용자가 준비한 실제 경로로 바꾼다. 예시 기준 위치는 저장소 루트다.

```powershell
python -m software.test.logger.evaluate_pr_curve --data datasets/quadcopter/data.yaml --split val
```

필수·선택 인자는 다음과 같이 구성한다.

- `--data`: 라벨이 있는 YOLO detection 데이터셋 YAML. 필수.
- `--split`: `val` 또는 `test`. 기본 `val`. 학습 데이터로 평가하지 않는다.
- `--model`: 기본 `software/vision/models/best.pt`. 코드 파일 기준으로 기본 경로를 계산한다.
- `--device`: 기본 `cpu`.
- `--imgsz`: 기본 `640`.
- `--batch`: CPU에서도 무리 없이 실행할 수 있는 기본값을 정한다.
- `--conf-min`: PR 평가용 검출 confidence 하한. 기본 `0.001`.
- `--operating-conf`: 실제 운용 기준점의 confidence. 기본 `0.3`.
- `--nms-iou`: NMS 설정. 평가용 정답 매칭 IoU와 구분하고 실제 사용값을 기록한다.
- `--max-det`: 이미지별 검출 상한. 실제 사용값을 기록한다.
- `--output-root`: 기본 `software/test/logger/_logs/`.
- `--plots`: 명시했을 때만 오프라인 그래프를 생성한다. 기본 꺼짐.
- `--notes`: 실험 설명. 선택.

평가 대상은 quadcopter로 고정한다. 모델·데이터셋 클래스 매핑을 검증하고, 현재 모델에서 class 0이 quadcopter가 아니면 명확한 오류로 종료한다. 다른 클래스로 자동 대체하거나 모든 클래스를 단일 클래스로 합치지 않는다.

입력 경로, YAML, split, 이미지, 라벨, 이미지 크기, 클래스 번호, bbox 정규화 범위와 수치의 유한성을 검증한다. 손상된 입력을 조용히 건너뛰어 평가 대상을 바꾸지 않는다. 배경 이미지의 빈 라벨은 지원하되, 예상하지 못한 라벨 누락을 임의로 정답 객체 0개로 처리하지 않는다. 라벨 없는 배경 이미지를 허용하는 데이터셋은 그 사실을 명시적으로 확인·기록할 수 있어야 한다.

## 4. PR 평가 범위와 계산 원칙

### 클래스 고정과 평가 프레임 선정은 구분한다

- PR 평가는 선택한 split의 **전체 이미지**를 대상으로 한다. 첫 검출 이전 이미지나 미검출 이미지를 제외하지 않는다.
- quadcopter가 없는 배경 이미지와 fixed-wing만 있는 이미지도 평가 이미지 목록에 유지한다. 그 이미지에 quadcopter를 잘못 검출하면 FP다.
- GT와 예측의 평가 클래스는 quadcopter로 필터링한다. fixed-wing GT를 quadcopter GT로 바꾸지 않는다.
- 이미지 순서·샘플링을 검출 성공 여부에 따라 바꾸지 않는다. 검출이 0개인 이미지도 로그에 남겨 FN을 계산할 수 있어야 한다.
- 모델의 검출 성능을 평가하므로 ByteTrack, track ID 유지, 제어용 단일 타깃 선택을 적용하기 전의 detection 결과를 사용한다.

### confidence와 IoU

- 운용 confidence `0.3`으로 먼저 잘라낸 예측만으로 전체 PR curve를 만들지 않는다. 낮은 `--conf-min`으로 예측을 얻은 뒤 confidence 기준을 변화시켜 계산한다.
- 각 confidence 기준의 포함 규칙은 `score >= threshold`로 명확히 정의한다. 동일 confidence의 예측이 임의의 순서에 따라 TP/FP 수를 바꾸지 않도록 처리한다.
- `pr_curve.csv`의 기본 정답 매칭 IoU는 0.50이다. AP50과 AP50–95는 구분한다. AP50–95는 IoU 0.50부터 0.95까지 0.05 간격의 기준을 사용한다.
- `--nms-iou`는 중복 검출 제거 설정이며 TP 판정 IoU를 바꾸는 인자로 취급하지 않는다.
- 동일 GT에 여러 예측을 중복 TP로 배정하지 않는다. Ultralytics의 정답 매칭·평가 로직을 우선 재사용하고, 설치된 버전의 결과와 일치하는지 검증한다.
- confidence 하한과 `max_det`에 따른 평가 제한을 메타데이터에 남긴다. 관측하지 못한 저신뢰도 구간을 임의의 곡선으로 채우지 않는다.

### 산출 지표

- Precision = TP / (TP + FP)
- Recall = TP / (TP + FN)
- F1 = 2 × Precision × Recall / (Precision + Recall)
- quadcopter AP50, AP50–95
- confidence 0.3 기본 운용 기준점의 TP, FP, FN, Precision, Recall, F1

AP 계산은 검증된 evaluator의 보간·적분 규칙을 따른다. 원시 threshold별 PR 값과 AP 계산용 보간 곡선을 혼동하지 않고 사용한 정의를 문서화한다. 분모가 0이거나 GT가 없어 정의되지 않는 값은 명시적으로 처리하고 빈 값·상태로 구분한다. 성공적인 측정값인 0과 미정의 값을 섞지 않는다.

## 5. 로그 저장 규칙과 파일 형식

평가 시작 시각(KST)을 `X=YYYYMMDD_HHMMSS`로 사용한다. 원본 추출물은 `_logs/X/`, 파생 분석은 `_logs/analysis/X/`에 저장한다. 기존 실험 폴더나 파일을 덮어쓰지 않는다. `--output-root` 지정 시에도 같은 상대 구조와 명명 규칙을 적용한다. timestamp 충돌은 명확한 오류로 처리한다.

### 원본 추출물: `_logs/X/`

| 파일 | 필수 내용 |
| --- | --- |
| `frames.csv` | `image_id,image_path,width,height,gt_count,prediction_count,status` — 검출 0개·정답 0개 이미지도 포함 |
| `predictions.csv` | `image_id,prediction_id,class_id,confidence,x1,y1,x2,y2` — 좌표는 원본 이미지 픽셀 기준, 낮은 confidence 하한과 NMS 적용 후 값 |
| `ground_truth.csv` | `image_id,annotation_id,class_id,x1,y1,x2,y2` — 평가에 사용한 quadcopter 정답 |
| `metadata.json` | 아래 재현성·실행 정보 |
| `README.md` | 실험 목적, 대상 클래스, 데이터, 주요 정의와 파생 결과 경로 |

전체 평가 이미지 목록은 `frames.csv`로 재현할 수 있어야 한다. 상대 경로의 기준을 메타데이터에 명시한다. 데이터셋 원본 이미지·영상을 로그 폴더에 복사하지 않는다.

### 파생 분석: `_logs/analysis/X/`

| 파일 | 필수 내용 |
| --- | --- |
| `pr_curve.csv` | `class_id,class_name,iou_threshold,confidence_threshold,tp,fp,fn,precision,recall,f1` |
| `summary.csv` | 이미지 수, GT 수, 예측 수, quadcopter AP50·AP50–95 및 유효 상태 |
| `operating_point.csv` | `--operating-conf` 기준 TP·FP·FN·Precision·Recall·F1과 매칭 IoU |
| `quality.json` | 입력 품질, 누락·손상, 이미지 처리 수, 실패·중단 여부, 계산 불가 사유 |

CSV는 표준 CSV 도구로 읽을 수 있게 작성하고 UTF-8 인코딩과 빈 값 규칙을 문서화한다. 예측 0개인 경우에도 파일 헤더와 전체 이미지 로그를 남긴다.

`metadata.json`에는 최소한 다음을 기록한다.

- run ID, KST 시작·종료 시각, 완료/중단/오류 상태와 원인
- 모델 경로·SHA-256, model class 이름과 평가 class ID
- 데이터셋 YAML 경로·내용 hash, split, 실제 평가 이미지 목록의 식별 정보
- 평가에 사용한 이미지·라벨의 재현성을 확인할 수 있는 manifest/hash 정보
- 이미지 수, quadcopter GT·예측 수
- Python·Ultralytics·PyTorch 버전, device, imgsz, batch
- confidence 하한, 운용 confidence, NMS IoU, max_det, 평가 IoU 목록
- 실제 전처리·NMS·정답 매칭·AP 계산 설정
- raw/analysis 경로, notes

이미지·라벨 hash 계산은 latency 측정 경로에 추가하지 않는다. PR 평가 자체의 입력 식별 작업으로 수행하고 평가 조건에 남긴다.

## 6. 오류와 종료

- 데이터셋·모델·라벨이 없으면 필요한 경로를 명확히 설명하고 비정상 종료한다.
- 필요한 데이터나 모델을 사용자 모르게 다운로드하지 않는다. 새 학습도 수행하지 않는다.
- 실행 중 오류·Ctrl+C가 발생하면 스트림을 닫고 가능한 범위의 원본 로그와 중단 사유를 남긴다. 부분 실행을 완료 평가로 표시하지 않는다.
- 전체 데이터셋에 quadcopter GT가 없으면 유효한 AP를 계산한 것처럼 표시하지 않는다. 배경에서 발생한 FP 정보는 보존한다.
- 기존 latency·motor logger와 펌웨어의 동작을 변경하지 않는다.

## 7. 검증과 완료 기준

`software/test/mock_verify/test_pr_curve_logger.py`에 성능 평가의 의미를 확인하는 합성 테스트를 추가한다. 실제 모델이나 장치를 요구하지 않도록 분리하고, 가능하면 설치된 Ultralytics evaluator와 작은 fixture의 수치를 대조한다.

필수 검증 항목:

1. GT와 일치하는 예측 1개 → TP 1개.
2. GT가 있지만 예측 없음 → FN 유지, 이미지 로그 유지.
3. 배경 이미지에서 quadcopter 오검출 → FP.
4. 동일 GT에 중복 예측 → TP 중복 집계 방지.
5. fixed-wing만 등장하거나 검출돼도 평가 클래스가 바뀌지 않음.
6. confidence 기준 변경과 동일 confidence 처리의 일관성.
7. NMS IoU와 정답 매칭 IoU를 구분하고 AP50·AP50–95를 혼동하지 않음.
8. 예측 0개, GT 0개, 빈 라벨, 손상·누락 입력을 명시적으로 처리.
9. 기존 출력 보호, raw/analysis 경로와 CSV schema, 메타데이터·중단 상태 보존.

기존 동작에 영향을 주는 변경이 있으면 해당 회귀 테스트도 실행한다. 테스트의 합성 수치를 실제 카메라·모델 성능으로 보고하지 않는다. 모델·검증 데이터가 준비돼 있을 때만 실제 오프라인 평가를 실행한다.

사용 안내를 `software/test/logger/README_pr_curve.md`에 추가한다. 데이터셋 준비 형식, 실제 실행 명령, 출력 파일, confidence·IoU 의미, 공개 모델 성능과 자체 측정의 구분을 설명한다.

완료 보고에는 구현 파일, 실행 명령, 테스트 결과, 실제 데이터 평가 수행 여부, 남은 입력·제약을 간결하게 명시한다. 데이터가 없어도 구현·합성 테스트까지는 마치되, 실측 PR curve를 추출했다고 표현하지 않는다.

## 참고 자료

- [Ultralytics validation](https://docs.ultralytics.com/modes/val/)
- [Ultralytics metrics reference](https://docs.ultralytics.com/reference/utils/metrics/)
- [현재 모델 정보](https://huggingface.co/TomSmail/drone-yolo-v1)

문서의 최신 API가 현재 설치 버전과 일치하는지는 구현 시 확인한다.
