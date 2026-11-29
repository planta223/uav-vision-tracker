# Latency logger v2

첫 quadcopter 검출 1회로 시작하는 전용 headless 측정 프로그램입니다. 검출 클래스는 실행 전체에서 quadcopter로 고정합니다. 기존 logger와 대시보드는 그대로 두고 별도로 실행합니다. 발사 기능은 포함하지 않습니다.

저장소 루트에서 프로젝트 Python 3.12 가상환경과 `software/requirements.txt`의 기존 의존성을 사용합니다.

```powershell
python -m software.test.logger.record_latency_v2 --camera 1 --port COM7 --seconds 60
```

`--seconds`는 필수이며 **첫 드론 검출 결과가 준비된 시각부터** 셉니다. 대기 시간, 모델 로딩 시간은 포함하지 않습니다. 대기 중에는 IDLE만 보내고 로그 폴더와 파일을 생성하지 않습니다. 첫 검출 프레임 자체의 vision 지연도 저장합니다. 첫 검출이 cold inference에서 발생하면 그 시간도 포함하며 warmup을 이유로 검출을 건너뛰지 않습니다.

시작 후 검출이 끊기거나 다시 검출돼도 기록과 종료 타이머를 유지합니다. 검출이 없을 때는 기존 AUTO의 `A,0,0,0`, 오래된 프레임에는 IDLE을 사용하는 기존 동작을 따릅니다. 지정 시간이 지나면 STOP/IDLE을 요청하고 남은 수신·쓰기 작업을 마칩니다. Python/OS 스케줄링과 장치 응답 때문에 종료 명령의 시각이 하드 실시간으로 보장되지는 않습니다. 종료 시점 이후 도착한 telemetry는 `events.csv`에서 `phase=drain`으로 구분합니다.

기본적으로 최초 검출은 시간 제한 없이 기다립니다. 대기 상한이 필요하면 `--detect-timeout 120`을 추가합니다. Ctrl+C, 카메라·추론·시리얼·디스크 오류, 1초 이상 ACK 유실은 조기 종료 사유이며 `metadata.json`에 남습니다. 검출 전에 종료하면 기록 파일은 만들지 않습니다.

콘솔에는 `INITIALIZING`, `WAITING`, `RECORDING`, `SAVED`/`STOPPED`, 오류만 표시합니다. 프리뷰, 오버레이, 실시간 그래프, 원본 영상, 검출 이미지는 생성하지 않습니다. 카메라·추론·시리얼 RX·CSV 쓰기는 별도 스레드이며, 제어 루프는 기본 20 Hz입니다. 밀린 제어 tick은 건너뛰며 명령을 몰아서 보내지 않습니다. CSV는 크기 제한 queue를 거쳐 비동기로 쓰고 약 1초 간격으로 flush합니다. queue overflow는 메타데이터의 `pc_log_dropped`에 기록합니다.

## 출력과 지연 정의

첫 검출 시각(KST)을 `X=YYYYMMDD_HHMMSS`로 사용해 `software/test/logger/_logs/X/`에 다음을 저장합니다. `--output-root`로 상위 폴더를 변경할 수 있고, 기존 `X/`는 덮어쓰지 않습니다.

| 파일 | 내용 |
| --- | --- |
| `vision.csv` | 프레임이 소프트웨어에 도착한 시각 → 검출·대상 선택·좌표 결과 준비 시각 |
| `communication.csv` | 시리얼 `write()` 진입 → PC가 완전한 C ACK 행을 받은 시각, 즉 애플리케이션 ACK RTT |
| `motor.csv` | 성공한 CAN 호출 완료 → 유효 조건을 만족하는 RPM 피드백을 MCU가 수신한 시각 |
| `events.csv` | 프레임 타이밍, 명령, LAT 원문 필드, 오류·유실·타이머 등의 원시 이벤트 |
| `metadata.json` | 실행 옵션, 모델 hash, 시계, 시작·예정 종료·정지 요청 시각, 종료 사유, 품질 카운터 |
| `README.md` | 기록 목적 요약 |

세 측정 CSV는 `seq,frame_id,motor_id,scenario,clock,timestamp_unit,start_timestamp,end_timestamp,latency_ms,status,details` 형식을 공유합니다. vision은 프레임당 1행, communication은 ACK가 도착한 명령당 1행, motor는 펌웨어가 보고한 응답 결과당 축별 1행입니다. 검출 유실 중 vision은 `status=target_lost`로 계속 쌓입니다. communication의 `details`에 시리얼 API 소요 시간과 MCU command handler 소요 시간도 보존합니다. ACK의 숫자 status는 기존 LAT 프로토콜의 명령 처리 상태입니다. ACK 도착 자체가 명령 적용 성공을 보장하지는 않습니다.

검출 전 handshake·펌웨어 이벤트 수와 유실은 메모리의 `startup_quality`로 보관해 종료 시 메타데이터에 포함합니다. query timeout 등으로 모터 측정이 무효화된 축은 검출 전 발생 여부와 관계없이 `feedback_axes_censored`에 남습니다.

통신 RTT를 2로 나누어 편도 지연이라고 부르지 않습니다. 세 구간은 서로 다른 경계이고 중첩될 수 있으므로 합산해서 E2E로 해석하지 않습니다. 카메라 timestamp는 센서 노출 시각이 아니라 `read()` 반환 직후 시각입니다.

## 모터 종료 timestamp와 역산

현재 LAT v1 펌웨어를 수정하지 않고 `A`, `F`, `R` 레코드를 사용합니다.

```text
motor_end_us   = F.a                         # MCU가 RPM 피드백을 받은 micros()
motor_start_us = (motor_end_us - R.a) mod 2^32
motor_start_us == A.a                        # 후보의 CAN 호출 완료 timestamp와 대조
motor_latency_ms = R.a / 1000                # 같은 MCU 시계에서 측정한 구간
```

`F`와 `R`의 명령 번호·축, query-to-RX 구간, RPM 임계값도 대조합니다. unsigned 32비트 `micros()` wraparound를 처리합니다. PC가 `F`/`R`을 수신한 시각은 별도의 `details`로 저장하며 모터 종료 timestamp로 사용하지 않습니다. **현재 프로토콜에는 PC–MCU 시계 동기화와 펌웨어 보고 queue 체류 시간이 없으므로, MCU 종료 timestamp를 정확한 PC 절대시각으로 변환하지 않습니다.**

모터 값은 기존 펌웨어가 인정하는 정지→회전 후보에만 유효합니다. 최근 200 ms 안의 정지 피드백(|RPM|≤1), 0→비영 target, 명령 이후 시작한 query, |RPM|≥2 등이 필요합니다. 다른 target으로 변경되면 후보가 취소될 수 있습니다. 따라서 AUTO 추적의 모든 명령에 모터 지연값이 생기는 것은 아닙니다. 100 ms 수준의 축별 RPM polling과 드라이버 샘플 나이가 포함되며 물리적 회전 시작 시각을 뜻하지 않습니다.

응답 실패·타임아웃·후보 취소는 `firmware_status_N`, 필요한 A/F 레코드 유실이나 timestamp 불일치는 `incomplete_trace`로 남기고 지연값을 비웁니다. 빈 값은 0으로 대체하지 않습니다. 정상 모터 행은 `status=observed`입니다. 종료 시 아직 결과가 없는 후보는 `quality.response_candidates_without_outcome`으로 집계합니다.

## 장치와 모델 옵션

기본값은 COM7, 카메라 1, 1280×720, calibration offset (+101,+134), confidence 0.3, CPU, `software/vision/models/best.pt`입니다. 기본 검출 클래스는 이름이 `quadcopter`인 클래스만 선택하며, 저장소 기본 모델에서는 `0=quadcopter`입니다. `1=fixed-wing`은 기록을 시작하거나 추적 대상을 대체하지 않습니다. quadcopter가 사라지고 fixed-wing만 보이면 `target_lost`로 기록하며 종료 타이머와 클래스 필터를 유지합니다. quadcopter 클래스가 없는 모델은 자동으로 다른 클래스를 선택하지 않고 오류를 표시합니다.

클래스 ID는 추론 시작 전에 확정해 전체 실행 동안 고정하고, `metadata.json`의 `drone_classes`, `class_selection`에 남깁니다. 각 검출 프레임의 `details.target_class_id`에도 실제 선택 클래스를 기록합니다. 이는 클래스 고정이며 동일 개체의 track ID 고정을 뜻하지는 않습니다. 명시적인 `--classes` 인자는 다른 고정 class ID로 설정을 바꿀 때만 사용합니다.

```powershell
python -m software.test.logger.record_latency_v2 --camera 1 --port COM7 --seconds 60 --classes 0 --detect-timeout 120
```

같은 COM 포트를 사용하는 다른 프로그램은 종료해야 합니다. LAT handshake가 없는 펌웨어에서는 측정을 시작하지 않습니다. 실행 옵션은 `--help`로 확인할 수 있습니다. 기존 `analyze_latency.py`는 v1 전용이므로 v2의 CSV에 그대로 적용하지 않습니다. v2는 측정 중 그래프·분석 산출물을 만들지 않습니다.

## 검증

저장소 루트에서 실행합니다.

```powershell
python -m unittest software.test.mock_verify.test_latency_v2 -v
```

테스트는 가짜 카메라·시계·시리얼을 사용합니다. 실제 카메라/COM 연결, 펌웨어 업로드, 모터 응답과 계측 부하는 하드웨어에서 별도로 확인해야 합니다.
