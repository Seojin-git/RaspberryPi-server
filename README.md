# RaspberryPi-server

라즈베리 파이 홈 서버용 경량 웹 대시보드입니다. 외부 패키지 설치 없이 Python 3 표준 라이브러리만으로 동작합니다.

## 주요 기능
- **실시간 하드웨어 사용량**: CPU 사용률, CPU 온도, 메모리(RAM) 사용량, 루트 저장공간(`/`) 사용량 및 가동 시간 표시
- **공유 메모장 (최대 50자)**: 50자 이내의 짧은 메모를 홈 네트워크 어디서나 띄우고 수정 가능 (`data/memo.json` 영구 저장)

## 실행 방법

```bash
python3 server.py --host 0.0.0.0 --port 8080
```

환경변수 `PORT`(기본값 `8080`) 및 `HOST`(기본값 `0.0.0.0`)로도 설정할 수 있습니다.

## 테스트 실행

```bash
python3 -m unittest discover -s tests
```
