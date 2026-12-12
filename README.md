# AstroPLC (대기환경 모사장비)
- original/        : 2026-12-11 수정 전 원본 소스
- modified/        : 수정본 (vapor_control, vapor_analysis, 메인 컨트롤러). 수정 구간은 `##### 수정 26.12.11 ###`, `##### 수정 26.12.12 ###` 등 날짜로 표시
  - 메인 파일 이름 규칙: `Turbulence_controller_v<버전>_<간단 수정내용>.py`. 수정할 때마다 버전을 0.1씩 올린다.
  - 현재: `Turbulence_controller_v4.0_FOG3 부스터.py`
  - 실행은 파일명과 무관(ui_async가 실행 중인 파일 자체를 읽음). 단, PyInstaller EXE 빌드 시에는
    메인 파일을 `Turbulence_controller.py`로 복사해 `--add-data "Turbulence_controller.py;."`로 넣어야 한다.
- field_settings/  : 현장 설정값 (setparameter_*.csv, turbulence_pattern.dat, heater_pid_settings.dat)
- logs/            : 수증기 실험 분석 로그

## 버전 이력
- v3.4: 원본 (original/)
- v3.7 FOG1,3 부스터 (2026-12-12): 전체 한글 주석, FOG2 초기값 3분 간격 재학습, 화면 Start 시 FOG1·3 부스트
- v3.8 FOG1 비례부스터 (2026-12-12): FOG3 제외(기구물 막힘), FOG1만 부스트. FOG1 듀티를 남은 차이에 비례해 12%~초기값 사이로 감소, 1초 샘플+5초 예측으로 목표+5%p에서 OFF, 정체 시 일반 제어 전환, OFF 후 60초간 FOG2 초기값 유지
- v3.9 FOG1 부스터 보정 (2026-12-12): v3.8 현장 로그 반영. FOG1 시작 듀티를 목표에 비례(100-목표 30%p 이상이면 초기값, 작으면 12%~초기값), 목표+5~15%p 구간에서만 비례 감소, 1초 샘플 5개 평균으로 예측 종료, 정체 판정 완화(90초 이후 30초 2%p), 안정 대기 중 목표보다 높게 정체되면 바로 일반 제어
- v4.0 FOG3 부스터 (2026-12-12): 막힌 노즐은 FOG1(이전 FOG3으로 잘못 알고 있었음). 부스터를 FOG3으로 변경, FOG1 사용 안 함. 7개 로그로 장비 모델 재조정(지연 약 5초, 시정수 약 45초, 약 12% 이하 무효). 비례 구간 5%p, 예측 0초, 안정 대기 30초
